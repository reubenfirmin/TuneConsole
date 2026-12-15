"""Prepare ordinary On Air playlists and send one-way playback commands.

Extension output is not a completion signal. Preparation starts from the
listener's action and publishes useful work independently of playback reports.
Now Playing is presentation/listening evidence, never permission to prepare,
dispatch or retry a command. Only YouTube/local source transitions may wait
for player state, inside the shared source-transition implementation.
"""
import json
import logging
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

from yt_playlist.core import radio_journal
from yt_playlist.core.activity import activity_for, cancellable_work, check_stopping, step_turn, WorkClosing
from yt_playlist.core.domain_lock import DomainLock
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_policy import RadioPolicy, SOURCE_IDENTITY
from yt_playlist.rec import choice_evidence, radio_tuning
from yt_playlist.web.radio_listening import RadioListening
from yt_playlist.web.radio_queue import RadioQueue
from yt_playlist.controllers.youtube.playback import QueueDelivery
from yt_playlist.web.native_queue import playback_for
from yt_playlist.web.radio_persistence import RadioPersistence, encode, restore
from yt_playlist.web.radio_recording_playback import RecordingRadioPlayback
from yt_playlist.rec.radio_restored import RestoredCandidates
from yt_playlist.composition.music_api_composition import music_api
from yt_playlist.web.radio_preparation import RadioPreparation
from yt_playlist.web.radio_projection import saved_view, status_view
from yt_playlist.web.radio_state import LaunchAdmission, Phase
from yt_playlist.web import radio_launch, radio_monitor, radio_transitions
from yt_playlist.core.worker_coordinator import Again, INTERACTIVE, finalizer
from yt_playlist.controllers.youtube.first_song_playlist import create_first_song_playlist
from yt_playlist.core.read_role import background_reads, is_background_read
from yt_playlist.library.live_plays import resolve_identity

logger = logging.getLogger(__name__)
USED_SEED_MENU = 'radio_used_seed_menu'


class PlaylistRadio:
    def __init__(self, ctx):
        self.ctx = ctx
        self.work = activity_for(ctx)
        self.lock = DomainLock('Radio state', reentrant=True)
        self.operation = DomainLock('Radio operation')
        self.seed_lock = DomainLock('Radio seed selection')
        self.seed_requests = 0
        self._action_lock = threading.Lock()
        self._action_serial = 0
        self.tuning_serial = 0
        self.session = None
        self.offer = None
        self.offer_id = None
        used_seed_menu = ctx.store.settings.get_setting(USED_SEED_MENU)
        self.used_seed_menu = used_seed_menu if isinstance(used_seed_menu, str) and used_seed_menu else None
        paused = lambda: getattr(ctx.store, 'activity_paused', False)
        self.persistence = RadioPersistence(ctx.store.radio_checkpoints, paused=paused, snapshot=self._checkpoint)
        self.playback = playback_for(ctx)
        self.policy = RadioPolicy(ctx.store, lambda: self.ctx.now_fn())
        self.listening = RadioListening(ctx.store, self.policy, self.lock, lambda: self.ctx.now_fn())
        self.recordings = RecordingRadioPlayback(ctx.store, lambda: music_api(ctx), lambda: ctx.now_fn())
        self.queue = RadioQueue(self.work, self.listening, self.recordings, self.operation,
            current=lambda s: self.session is s, persist=lambda s: self._persist(s),
            notify=self._notify_ui, deliver=lambda s: self.playback.schedule(self._delivery(s)))
        self.preparation = RadioPreparation(ctx.store, self.policy, self.work, lambda: self.ctx.now_fn())
        self.preparing = False
        self.checked_checkpoint = False
        self.launch_requests = {}
        self.launch_results = OrderedDict()
        self.launch_receipts = OrderedDict(self.persistence.launch_receipts())
        self.cancelled_launches = OrderedDict()
        self._background_steps = {}
        if hasattr(ctx.bridge, 'add_listener'):
            ctx.bridge.add_listener(self._on_bridge_event)

    @staticmethod
    def _is_audible_snapshot(snap):
        return (
            isinstance(snap, dict)
            and bool(snap.get('video_id'))
            and bool(snap.get('output_ready'))
            and not snap.get('paused')
            and not snap.get('ended')
            and not snap.get('muted')
            and not snap.get('tab_muted')
        )

    def _on_bridge_event(self, kind, previous=None, current=None):
        if kind not in ('observe', 'resume'):
            return
        prev_snap = previous[0] if isinstance(previous, tuple) else previous
        curr_snap = current[0] if isinstance(current, tuple) else current
        if not self._is_audible_snapshot(curr_snap):
            return
        if self._is_audible_snapshot(prev_snap) and curr_snap.get('video_id') == prev_snap.get('video_id'):
            return
        with self.lock:
            s = self.session
            wake = bool(self._is_current(s) and s.monitoring)
        if wake:
            self._wake(s)

    def _schedule_steps(self, name, steps, *, parallel=False):
        self._background_steps[name] = steps
        self.work.schedule(name, lambda: self._advance_steps(name), parallel=parallel)

    def _advance_steps(self, name):
        steps = self._background_steps.get(name)
        if steps is None:
            return
        more, result = step_turn(steps)
        if more:
            return result
        self._background_steps.pop(name, None)

    def _wake(self, s):
        """Bring the existing coordinator turn forward after a user action.

        There is no sleeping Radio thread to signal. Reuse the same iterator
        and named turn; never launch another monitor or run it on the caller.
        """
        s.wake.set()
        name = f'radio-session-{id(s)}'
        if name in self._background_steps and self.work.accepting:
            self.work.schedule(name, lambda: self._advance_steps(name), parallel=True)

    def _notify_ui(self, *, playback=False):
        live = getattr(self.ctx, 'live_events', None)
        if live is None:
            return
        live.notify('radio')
        if playback:
            live.notify('playback')

    def stop_workers(self):
        with self.lock:
            s = self.session
        if s:
            self.queue.cancel(s)
            self.playback.cancel(s.delivery)
        for name in tuple(self._background_steps):
            self.work.coordinator.cancel(name)
        # A reader may currently be executing next(steps). Drop scheduled
        # ownership; its cancellation boundary unwinds the generator. Closing
        # it here would race that reader ("generator already executing").
        self._background_steps.clear()

    def _playing(self):
        """Read card presentation only; this sample never owns session work."""
        return self.ctx.bridge.now_playing or {}

    def _is_current(self, s):
        # App session ownership survives absent or changing provider output.
        return bool(s and not s.stop.is_set() and not s.stopped_by_user)

    def is_active(self) -> bool:
        """Report whether a live radio session is currently active in memory."""
        with self.lock:
            return bool(self._is_current(self.session))

    def record_rating(self, recording, status, at):
        # A local dislike can advance the queue before its rating write finishes.
        with self.lock:
            s = self.session
            if not self._is_current(s) or at < s.started_at:
                return
            for collection in (s.tracks, s.heard):
                for track in collection:
                    if track.get('recording_id') == recording:
                        track['rating_status'] = status
                        track['liked'] = status == 'LIKE'
            visit = next((event for event in reversed(s.journal) if event['kind'] == 'slot'
                          and event['at'] is not None and event['at'] <= at), None)
            if visit and visit['recording'] == recording:
                s.journal.append(dict(kind='rating', at=at, recording=recording, status=status))
            s.feedback_dirty = True
            s.wake.set()

    def _ensure_monitor(self, s, *, mark_active=True, feedback=False, metadata=False):
        with self.lock:
            if s is not self.session or not self._is_current(s):
                return
            if mark_active:
                s.last_active_at = time.monotonic()
            if feedback:
                s.feedback_dirty = True
            if metadata:
                s.metadata_dirty = True
            if s.monitoring:
                s.wake.set()
            elif self.work.accepting:
                self._start_monitor(s)

    def notify_feedback(self):
        with self.lock:
            s = self.session
            if not self._is_current(s):
                return
            s.feedback_dirty = True
            s.wake.set()

    def notify_metadata(self, keys=None):
        with self.lock:
            s = self.session
            if not self._is_current(s):
                return
            if keys is not None:
                wanted = set(keys)
                if not wanted:
                    return
                session_keys = {
                    *(t.get('key') for t in s.tracks),
                    *(t.get('key') for t in s.heard),
                    *(t.get('key') for branch in (getattr(getattr(s, 'directions', None), 'slots', ()) or ())
                      if branch for t in branch.get('tracks', ())),
                }
                if not wanted.intersection(session_keys):
                    return
            s.metadata_dirty = True
            s.wake.set()

    def note_live_playback(self, body):
        if not isinstance(body, dict) or body.get('paused') is not False or body.get('ended'):
            return
        vid = body.get('videoId') or body.get('video_id')
        if not vid:
            return
        with self.lock:
            s = self.session
            if not self._is_current(s) or vid not in radio_monitor._session_videos(s):
                return
            s.last_active_at = time.monotonic()
            s.feedback_dirty = True
            s.metadata_dirty = True
            if s.monitoring:
                s.wake.set()
            elif self.work.accepting:
                self._start_monitor(s)

    def note_local_playback(self, local_id, kind):
        if not local_id or kind in ('pause', 'paused', 'stop', 'stopped'):
            return
        with self.lock:
            s = self.session
            if not self._is_current(s):
                return
            local_ids = {
                *(t.get('local_id') for t in s.tracks),
                *(t.get('local_id') for t in s.heard),
            }
            if local_id not in local_ids:
                return
            s.last_active_at = time.monotonic()
            if s.monitoring:
                s.wake.set()
            elif self.work.accepting:
                self._start_monitor(s)

    def prepare(self):
        """Schedule preparation without waiting on session work or browser replies."""
        if self.ctx.store.activity_paused:
            return
        # Opening the panel can request a warm-up. Keep this request short;
        # neither a provider report nor its absence schedules the worker.
        if not self.lock.acquire(blocking=False):
            return
        try:
            if self.session is not None:
                return
            settled = self.checked_checkpoint
            if (self.preparing or not self.work.accepting or (self.offer is not None and settled)
                    or self.launch_requests):
                return
            self.preparing = True
            serial = self.tuning_serial
        finally:
            self.lock.release()
        def warm():
            try:
                if self.ctx.store.activity_paused:
                    return
                with self.work.worker_run('radio_prepare'), background_reads(), \
                        cancellable_work(lambda: serial != self.tuning_serial):
                    check_stopping()
                    self.join()
                    self.checked_checkpoint = True
                    if self.offer is None and self.session is None:
                        with cancellable_work(lambda: serial != self.tuning_serial or self.seed_requests > 0):
                            self.seeds()
                            if self.offer_id:
                                self._notify_ui()
            except Exception:
                logger.debug("Radio preparation deferred", exc_info=True)
            finally:
                with self.lock:
                    self.preparing = False
        try:
            self.work.start_worker(warm, name="radio-prepare")
        except Exception:
            self.preparing = False
            raise

    def state(self, *, reader=None):
        """Project the live or saved session without loading and filtering seed menus."""
        with self.lock:
            if self.session is not None or self.launch_requests:
                return self.status()
        with self.ctx.store.read_view() if reader is None else nullcontext(reader) as reader:
            try:
                saved = self.persistence.view(reader) or {}
            except (ValueError, KeyError, TypeError):
                saved = {}
            state = saved_view(saved, active=bool(saved.get('app_owned') and not saved.get('stopped')))
        with self.lock:
            if self.used_seed_menu is not None:
                state['used_seed_menu'] = self.used_seed_menu
        return state

    def bootstrap(self, *, reader=None):
        """Return the panel's session and currently eligible seed suggestions."""
        store = self.ctx.store if reader is None else reader
        state = self.state(reader=reader)
        with self.lock:
            known_menu = self.session is not None or self.used_seed_menu is not None
        if state.get('active') and known_menu:
            return {"state": state, "seeds": [], "seedMenu": None,
                    "playback": {"connected": self.ctx.bridge.connected, "now_playing": self._playing() or None}}
        # Older saved offers may have a durable choice receipt without the
        # separate used-menu pointer. Recover that receipt before projecting an
        # active saved job, whose panel intentionally omits the starter grid.
        menu_id, tracks = self._seed_offer(store)
        with self.lock:
            used_menu = self.used_seed_menu
        if used_menu is not None and 'used_seed_menu' not in state:
            state['used_seed_menu'] = used_menu
        if state.get('active'):
            return {"state": state, "seeds": [], "seedMenu": None,
                    "playback": {"connected": self.ctx.bridge.connected, "now_playing": self._playing() or None}}
        if menu_id and menu_id == self.used_seed_menu:
            state['used_seed_menu'] = menu_id
            menu_id, tracks = None, ()
        return {"state": state, "seeds": self._eligible_seeds(tracks, store=store),
                "seedMenu": menu_id,
                "playback": {"connected": self.ctx.bridge.connected, "now_playing": self._playing() or None}}

    def _seed_offer(self, store):
        with self.lock:
            if self.offer is not None:
                return self.offer_id, self.offer
            used = self.used_seed_menu
        try:
            offer = json.loads(store.settings.get_setting('radio_seed_offer') or '{}')
        except (ValueError, TypeError):
            offer = {}
        menu_id, tracks = offer.get('menu_id'), offer.get('tracks', [])
        if tracks and not offer.get('artist_diversity'):
            from collections import Counter
            from yt_playlist.rec.radio_startup import seed_artist
            counts = Counter(artist for track in tracks if (artist := seed_artist(track)))
            if any(count > 2 for count in counts.values()):
                return None, ()
        if menu_id and menu_id != used and tracks and choice_evidence.has_recorded_choice(
                store, menu_id, (track.get('video_id') or track['key'] for track in tracks)):
            # Previously saved grids may already have a choice receipt.
            with self.lock:
                if self.offer is None and self.used_seed_menu == used:
                    self.used_seed_menu = menu_id
        return menu_id, tracks

    def seed_menu_is_stale(self, menu_id):
        with self.lock:
            return bool(menu_id and (menu_id == self.used_seed_menu
                                     or self.offer_id is not None and menu_id != self.offer_id))

    def starter_seed(self, menu_id, video_id, *, automatic=True):
        """Revalidate only the clicked song for the setup exception."""
        from yt_playlist.rec.radio_startup import eligible_seeds

        current_menu, tracks = self._seed_offer(self.ctx.store)
        if menu_id != current_menu or menu_id == self.used_seed_menu:
            return False
        track = next((track for track in tracks if video_id in (track['key'], track.get('video_id'))), None)
        return track is not None and bool(eligible_seeds(self.ctx.store, [track], self.ctx.now_fn(),
                                                       automatic=automatic))

    def _persist(self, s):
        """Save the ordinary session through its checkpoint repository."""
        self.persistence.save(s, store=self.ctx.store, now=self.ctx.now_fn())

    def _checkpoint(self, s):
        """Capture current state under save ownership; never wait for I/O here."""
        with self.lock:
            if s is not self.session or not s.local_id:
                return
            s.settle()
            return encode(s)

    def join(self, *, cancelled=None):
        """Restore the saved application job; playback reports never admit it."""
        with self.lock:
            s = self.session
            if s and (s.monitoring or s.stopped_by_user):
                return self.status()
            serial = self.tuning_serial
        if s is None:
            # Build from the ordinary saved playlist only. No reconnect or
            # now-playing report can adopt an unrelated native playlist.
            state = None
            try:
                state = self.persistence.load()
                if state and state.get('app_owned'):
                    candidates = RestoredCandidates(self.ctx.store, self.ctx.now_fn, state, RadioCandidates)
                    s = restore(state, candidates)
                    self.recordings.reconcile(s)
            except (ValueError, KeyError, TypeError):
                logger.warning('Could not restore the saved Radio Session', exc_info=True)
            with self.lock:
                if (self.session is not None or serial != self.tuning_serial
                        or cancelled is not None and cancelled.is_set()):
                    if s is not None:
                        s.stop.set()
                    return self.status()
                self._expire_cancelled_launches()
                if s and s.launch_id in self.cancelled_launches:
                    s.request_stop(reason='cancelled_launch_restored')
                    s.move(Phase.STOPPED)
                self.session = s
            if (s and s.stopped_by_user and s.phase != (state or {}).get('phase')
                    and self.ctx.store.playlists.device_playlist(s.local_id) is not None):
                if self.work.coordinator.current:
                    self._persist(s)
                else:
                    self.work.submit(self._persist, s)
        with self.lock:
            current = self.session
        live_now = radio_monitor.is_playback_live(self, current) if current is not None else False
        with self.lock:
            s = self.session
            restored_active = bool(
                s and not s.stopped_by_user and self._is_current(s) and self.work.accepting
            )
            started_monitor = False
            if restored_active:
                s.stop = threading.Event()
                if s.playback_intent is None:
                    s.playback_intent = self.ctx.bridge.current_playback_intent()
                if live_now and not s.monitoring:
                    s.last_active_at = time.monotonic()
                    self._start_monitor(s)
                    started_monitor = True
                if s.position >= 0 and (live_now or s.directions.filling or not any(s.directions.slots)):
                    self.queue.prepare(s)
        if started_monitor:
            self._notify_ui(playback=True)
        return self.status()

    def _start_monitor(self, s):
        s.monitoring = True
        try:
            self._schedule_steps(f'radio-session-{id(s)}', self._monitor_recordings(s), parallel=True)
        except Exception:
            s.monitoring = False
            raise

    def _observe_recording_progress(self, s):
        """Advance the active session forward from confirmed live YouTube playback.

        Native YouTube playback notifies the server directly over /bridge/ws.
        Reconciling confirmed forward progress here keeps On Air replenishing
        even when no TuneConsole tab is open, focused, or polling.
        """
        return radio_monitor.observe_recording_progress(self, s, resolve_identity_fn=resolve_identity)

    def _monitor_recordings(self, s):
        """Maintain the application's job and reconcile live YouTube progress.

        Restoring rejoins preparation without another Play. Provider work and
        catalog calculations stay on workers; confirmed live YouTube playback
        on the session's mirror playlist can advance forward rotation even
        without an open TuneConsole tab.
        """
        return radio_monitor.monitor_recordings(self, s)

    def _maintain_recordings(self, s):
        """Refresh useful session evidence on the recurring application reader.

        Enrichment, accumulated feedback and newly published group pools are
        independent of player callbacks. Capture rows briefly, calculate without
        domain locks, and merge by recording identity so saved audio stays fixed.
        """
        return radio_monitor.maintain_recordings(self, s, radio_candidates_cls=RadioCandidates)

    @finalizer
    def _publish_recording_feedback(self, s, source, result):
        """Merge one reader sample; completed streams remain useful work.

        Feedback requests the next independent pass. It never rewinds a saved
        queue, changes its current song, or waits for extension execution.
        """
        return radio_monitor.publish_recording_feedback(self, s, source, result)

    @finalizer
    def _publish_recording_metadata(self, s, source, result):
        return radio_monitor.publish_recording_metadata(self, s, source, result)

    @finalizer
    def _publish_recording_upgrade(self, s, source, selected, upgrade, *, swapped=None):
        return radio_monitor.publish_recording_upgrade(
            self, s, source, selected, upgrade, swapped=swapped,
        )

    def _eligible_seeds(self, tracks, *, store=None):
        """Recheck cached suggestions without rebuilding models or changing the offer."""
        from yt_playlist.rec.radio_startup import eligible_seeds
        store = self.ctx.store if store is None else store
        return eligible_seeds(store, tracks, self.ctx.now_fn(), automatic=True)

    def seeds(self):
        foreground = not is_background_read()
        if foreground:
            with self.lock:
                self.seed_requests += 1
        try:
            with self.seed_lock:
                check_stopping()
                menu_id, offered = self._seed_offer(self.ctx.store)
                if menu_id and menu_id != self.used_seed_menu:
                    tracks = self._eligible_seeds(offered)
                    if tracks and menu_id != self.used_seed_menu:
                        return {'tracks': tracks, 'menu_id': menu_id}
                tracks, menu_id = self.listening.starter_offer()
                if menu_id:
                    # Keep the issued menu usable while its saved copy waits.
                    with self.lock:
                        self.offer, self.offer_id = tracks, menu_id
                    if not self.ctx.store.activity_paused:
                        saved = json.dumps({'tracks': tracks, 'menu_id': menu_id, 'artist_diversity': 1})
                        # Settings writes publish the output file on a query-only
                        # reader and finalize only the bounded SQL reservation/commit.
                        self.work.start_worker(self.ctx.store.settings.set_setting,
                                               args=('radio_seed_offer', saved),
                                               name='radio-seed-offer')
                return {'tracks': tracks, 'menu_id': menu_id}
        finally:
            if foreground:
                with self.lock:
                    self.seed_requests -= 1

    @property
    def active(self):
        with self.lock:
            return bool(self._is_current(self.session))

    def playlist_at_receipt(self):
        """Read the selected queue without waiting for a saved checkpoint or a mirror."""
        session = self.session
        if session is None:
            return self.persistence.unjoined_playlist_id
        return session.local_id if self._is_current(session) else None

    def collection_protected_playlist(self):
        """Keep the live radio destination through startup and gaps between reports."""
        with self.lock:
            s = self.session
            if s is not None and s.local_id and self._is_current(s):
                local_id = s.local_id
            else:
                local_id = None
        # An app-owned episode plays from its local queue, so the bridge cannot
        # identify its YouTube mirror as the playlist being played.
        playlist = self.ctx.store.playlists.get_playlist(local_id) if local_id else None
        return playlist.provider_playlist_id if playlist else None

    def status(self):
        with self.lock:
            s = self.session
            state = status_view(s, active=bool(self._is_current(s)),
                                connected=self.ctx.bridge.connected, now=time.monotonic())
            if self.used_seed_menu is not None:
                state['used_seed_menu'] = self.used_seed_menu
            if s and s.stopped_by_user:
                state['starting'] = False
            state['starting'] |= any(not request.is_set() for request in self.launch_requests)
            state['stopping'] = any(request.is_set() for request in self.launch_requests)
            state['stopping_launches'] = list(dict.fromkeys(
                launch.launch_id for request, launch in self.launch_requests.items()
                if launch.launch_id is not None and request.is_set()))
            return state

    def learn_duration(self, video_id, duration):
        """Refresh exact-video display metadata without changing playback or its queue."""
        changed = False
        with self.lock:
            s = self.session
            if s is None:
                return
            before = s.metadata_revision
            tracks = [{**t, 'duration': duration} if t.get('video_id') == video_id else t for t in s.tracks]
            s.accept_tracks(tracks, self.ctx.now_fn())
            changed = s.metadata_revision != before
        if changed:
            self._notify_ui()

    def history_tracks(self, state, *, reader=None):
        """Render live metadata even when repair deliberately discarded catalog writes."""
        history = state.get('history', [])
        if not history:
            return []
        with self.lock:
            s = self.session
            live = self._is_current(s)
            live_tracks = [dict(t) for t in s.tracks] if live and s else []
        by_pair = {(t.get('key'), t.get('video_id')): t for t in live_tracks if t.get('key')}
        by_key = {t.get('key'): t for t in live_tracks if t.get('key')}
        merged = [
            {**t, **live_row} if (live_row := by_pair.get((t.get('key'), t.get('video_id'))) or by_key.get(t.get('key')))
            else dict(t)
            for t in history
        ]
        missing_details = [
            t['key'] for t in merged
            if not live or not t.get('title') or not t.get('artist') or t.get('recording_id') is None
            or 'rating_status' not in t
        ]
        store = self.ctx.store if reader is None else reader
        stored = store.radio_catalog.recording_details(missing_details) if missing_details else {}
        enriched = [{**t, **stored.get(t['key'], {})} for t in merged]
        missing_durations = list({t['video_id'] for t in enriched if t.get('video_id') and not t.get('duration')})
        durations = store.tracks.durations_for_videos(missing_durations) if missing_durations else {}
        return [{**t,
                 'duration': durations[t['video_id']] if t.get('video_id') in durations
                 else stored.get(t['key'], {}).get('duration', t.get('duration'))} for t in enriched]

    def _finish_episode(self, s, episode_id, ending, at):
        return radio_launch.finish_episode(self, s, episode_id, ending, at)

    def stop(self, *, launch_id=None, episode_id=None, ending=None):
        return radio_launch.stop_radio(self, launch_id=launch_id, episode_id=episode_id, ending=ending)

    def seen(self, menu_id):
        if self.session is None:
            self.join()
        result, keys = self.listening.seen(self.session, menu_id)
        worker = getattr(self.ctx, "enrich_worker", None)
        if worker and keys:
            worker.prioritize(list(keys))
        return result

    def _refresh_now(self, s):
        """Schedule one bounded-cadence sample even when no Radio page is polling."""
        now = self.ctx.now_fn()
        with self.lock:
            candidates = s.candidates
            if (s is not self.session or s.stop.is_set() or not self.work.accepting
                    or not getattr(candidates, 'model_ready', True) or not candidates.modes or s.now_refreshing
                    or now - candidates.now_sampled_at < radio_tuning.NOW_REFRESH_SECONDS
                    or (s.now_requested_at is not None
                        and now - s.now_requested_at < radio_tuning.NOW_REFRESH_SECONDS)):
                return False
            s.now_refreshing, s.now_requested_at = True, now

        def refresh():
            try:
                with self.work.worker_run('radio_now'), self.preparation.sample_now(s, candidates, now) as (snapshot, sample):
                    def publish():
                        with self.operation, self.lock:
                            if s is self.session and s.candidates is candidates and not s.stop.is_set():
                                candidates.apply_now(sample)
                    # The reader must not own a domain lock while waiting for
                    # the writer. Keep useful completed evidence; newer listens
                    # enter the next sample rather than invalidating this one.
                    snapshot.publish(publish, validate_inputs=False)
            except Exception:
                logger.debug("Radio current-listening refresh deferred", exc_info=True)
            finally:
                with self.lock:
                    s.now_refreshing = False
        try:
            self.work.start_worker(refresh, name="radio-now")
            return True
        except Exception:
            with self.lock:
                s.now_refreshing = False
            raise

    def reserve_action(self):
        """Order user requests independently of work holding the session lock."""
        with self._action_lock:
            self._action_serial += 1
            return self._action_serial

    def _select_version_policy(self, s):
        """Read recording version exclusions on the caller's reader, never on the writer."""
        source = s.candidates
        model = source._model if isinstance(source, RestoredCandidates) else source
        query = getattr(model, 'version_policy', None) if model is not None else None
        return query() if callable(query) else self.ctx.store.tracks.version_policy()

    def _finish_select(self, s, result, menu_capture, choice_payload, entry_position, status):
        now = self.ctx.now_fn()
        if menu_capture is not None:
            self.listening.write_menu_capture(menu_capture, now=now)
        if choice_payload is not None:
            choice_evidence.safe_respond(self.ctx.store, choice_payload[0], 'choice', now,
                                         option_id=choice_payload[1], details=choice_payload[2])
        if entry_position is not None:
            result = {**result, 'entries': self.recordings.entries(s, position=entry_position, count=1)}
        self._notify_ui(playback=True)
        return {**status, **result}

    def select(self, proposal_id, menu_id, video_id=None, *, recording_key=None, serial=None, intent=None):
        # Selection changes the application's saved queue. Keep read-only
        # lookup, version-policy loading, journal writes and entry resolution
        # off the single SQLite writer thread; only the short playlist/checkpoint
        # mutation runs on the writer.
        from yt_playlist.core.action_errors import ActionInputError
        from yt_playlist.web.radio_projection import history_tracks, upcoming_tracks

        serial = self.reserve_action() if serial is None else serial
        if self.session is None:
            self.join()
        key = recording_key
        if key is None and video_id:
            row = self.ctx.store.radio_catalog.details([video_id]).get(video_id)
            key = row['key'] if row else None

        # Fast-path read checks outside the writer: stale/unchanged choices and
        # already-queued song clicks require no playlist SQLite mutation.
        with self.lock:
            s = self.session
            if s is None or serial <= self.tuning_serial or not self._is_current(s):
                return {'ok': False, **self.status()}
            slot, branch = s.directions.find(proposal_id)
            if menu_id != s.directions.menu_id or branch is None:
                return {'ok': False, 'stale': True, **self.status()}
            if key is None and slot == s.directions.active:
                return {'ok': True, 'unchanged': True, **self.status()}
            queued = (next((i for i, saved in enumerate(s.tracks)
                            if i > s.position and saved['key'] == key), None)
                      if key is not None and slot == s.directions.active else None)
            local_id = s.local_id

        if key is not None and queued is not None and not self.work.coordinator.writing:
            playlist = self.ctx.store.playlists.device_playlist(local_id)
            if playlist is not None and queued < len(playlist['entries']):
                expected_occurrence = playlist['entries'][queued]['id']
                entries = self.recordings.entries(s, position=queued, count=1, playlist=playlist)
                menu_capture = choice_payload = None
                with self.operation, self.lock:
                    if s is not self.session or serial <= self.tuning_serial or not self._is_current(s):
                        return {'ok': False, **self.status()}
                    slot, branch = s.directions.find(proposal_id)
                    if menu_id != s.directions.menu_id or branch is None:
                        return {'ok': False, 'stale': True, **self.status()}
                    tracks = upcoming_tracks(branch['tracks'],
                                             history_tracks(s.tracks, s.heard, s.position, s.furthest),
                                             s.tracks[max(0, s.furthest) + 1:],
                                             excluded={t['key'] for t in s.tracks if t.get('unplayed')})
                    track = next((t for t in tracks if t['key'] == key), None)
                    if track is None:
                        return {'ok': False, 'stale': True, **self.status()}
                    current_queued = self.recordings.reusable_queued_position(s, slot, branch, track)
                    if (current_queued == queued and entries
                            and entries[0].get('occurrenceId') == expected_occurrence
                            and entries[0].get('recordingKey') == key):
                        menu_capture = self.listening.prepare_menu_capture(s)
                        chosen_at = self.ctx.now_fn()
                        radio_journal.offered(s.journal, menu_capture, chosen_at)
                        s.journal.append(dict(kind='song', at=chosen_at, menu=s.directions.exposure_id,
                                              slot=slot, recording=track.get('recording_id')))
                        choice_payload = (s.directions.exposure_id, branch['id'], {
                            'episode_id': s.episode_id, 'slot': slot, 'recording_key': key,
                        })
                        s.directions.active = slot
                        s.error = s.selection_error = None
                        s.choices[track['key']] = {'id': branch['id'], 'menu_id': s.directions.exposure_id}
                        index = branch['tracks'].index(track)
                        s.directions.continuation_excluded.update(t['key'] for t in branch['tracks'][:index])
                        s.selected_occurrence_id = expected_occurrence
                        self.tuning_serial = serial
                        status = self.status()
                    else:
                        status = None
                if status is not None:
                    self._ensure_monitor(s, feedback=True, metadata=True)
                    self.work.submit(self._save_recording_progress, s).add_done_callback(
                        self._recording_progress_finished)
                    return self._finish_select(s, {'ok': True, 'entries': entries},
                                               menu_capture, choice_payload, None, status)

        for attempt in range(2):
            versions = self._select_version_policy(s)

            def commit():
                persist = False
                with self.operation, self.lock:
                    current = self.session
                    if current is None or current is not s or serial <= self.tuning_serial or not self._is_current(current):
                        return None, None, None, None, self.status()
                    menu_capture = self.listening.prepare_menu_capture(current)
                    chosen_at = self.ctx.now_fn()
                    result = self.recordings.select(current, proposal_id, menu_id, key,
                                                    on_queue_change=self.queue.selected,
                                                    version_policy=versions,
                                                    record_choice=False, resolve_entries=False)
                    choice_payload = result.pop('_choice', None)
                    entry_position = result.pop('_entry_position', None)
                    if result['ok'] and not result.get('unchanged'):
                        radio_journal.offered(current.journal, menu_capture, chosen_at)
                        current.journal.append(dict(kind='song' if key else 'choice', at=chosen_at,
                            menu=choice_payload[0], slot=choice_payload[2]['slot'],
                            recording=choice_payload[2]['recording_id']))
                        self.tuning_serial = serial
                        persist = True
                    status = self.status()
                if persist:
                    self._persist(current)
                    self._ensure_monitor(current, feedback=True, metadata=True)
                    self.playback.schedule(self._delivery(current), publish=False)
                return result, menu_capture, choice_payload, entry_position, status

            try:
                result, menu_capture, choice_payload, entry_position, status = self.work.command(commit)
            except ActionInputError as exc:
                if exc.code == 'version_preview_changed' and attempt == 0:
                    continue
                raise
            if result is None:
                return {'ok': False, **status}
            return self._finish_select(s, result, menu_capture, choice_payload, entry_position, status)

    def reserve_tuning(self):
        """Own Apply before its access check or catalog reads can wait."""
        with self.lock:
            self.tuning_serial = self.reserve_action()
            return self.tuning_serial

    @work_span("radio: apply stream tuning", announce=True)
    def tune(self, values, *, serial=None):
        if not self.work.coordinator.current:
            # Local callers obey the same reader/writer ownership as HTTP.
            # Running a standalone finalizer here would take the operation
            # lock before the database, opposite to the coordinator writer.
            return self.work.start_worker(lambda: self.tune(values, serial=serial),
                                          worker='radio_tuning', priority=INTERACTIVE).result()
        values = radio_tuning.controls(values)
        serial = self.reserve_tuning() if serial is None else serial
        if self.session is None:
            self.join(cancelled=SimpleNamespace(is_set=lambda: serial != self.tuning_serial or not self.work.accepting))
        s = self.session
        if s is None or not self._is_current(s):
            return {'ok': False, 'tune_reason': 'superseded', **self.status()}
        current = lambda: (s is self.session and serial == self.tuning_serial and self._is_current(s))
        prepared, adopted, retired = None, [False], [None]
        try:
            with cancellable_work(lambda: not current()):
                # Candidate loading is detached from both the operation
                # lock and the frontend FIFO. Stop/Play/select stay usable.
                check_stopping()
                self._observe_recording_progress(s)
                prepared = self.recordings.prepare_tuning(s, values)
            if current():
                self._observe_recording_progress(s)
            applied, _ = self._publish_recording_tuning(s, prepared, serial,
                                                        adopted=adopted, retired=retired)
            return {'ok': applied, **({} if applied else {'tune_reason': 'superseded'}), **self.status()}
        except WorkClosing:
            return {'ok': False, 'tune_reason': 'superseded', **self.status()}
        finally:
            if retired[0] is not None:
                retired[0].close()
            # A checkpoint failure can follow adoption of the prepared model.
            # Retain that live owner so the same controls can repair the save;
            # close only a calculation superseded before it was adopted.
            if prepared is not None and not adopted[0] and not prepared[2]:
                prepared[1].close()

    @finalizer
    def _publish_recording_tuning(self, s, prepared, serial, *, adopted=None, retired=None):
        """Apply one current control change, then schedule independent streams."""
        truncated = False
        with self.operation, self.lock:
            if (s is not self.session or serial != self.tuning_serial or not self._is_current(s)
                    or prepared is not None and s.candidates is not prepared[0]):
                return False, None
            retired_candidates = None
            if prepared is not None:
                self.queue.directions.cancel(s)
                before_tracks = len(s.tracks)
                retired_candidates = self.recordings.apply_tuning(s, prepared)
                s.journal.append(dict(kind='tune', at=self.ctx.now_fn(), tuning=dict(s.candidates.tuning)))
                truncated = len(s.tracks) < before_tracks
                if adopted is not None:
                    adopted[0] = True
                if retired is not None:
                    retired[0] = retired_candidates
                # Existing previews remain useful while replacement streams
                # run independently. Active completion replenishes the saved
                # tail; Apply never waits for an alternative stream to finish.
                self.queue.directions.request(s, force=True)
        if truncated and s is self.session and self._is_current(s) and self.work.accepting:
            self.playback.schedule(self._delivery(s))
        # Retrying the same controls must still repair an earlier failed
        # checkpoint write. The live model may already hold those values;
        # preparation returning None does not establish durable storage.
        self._persist(s)
        self._ensure_monitor(s, feedback=True, metadata=True)
        self._notify_ui()
        return True, retired_candidates

    def _expire_cancelled_launches(self):
        return radio_launch.expire_cancelled_launches(self)

    @contextmanager
    def launch_request(self, launch_id=None):
        """Reserve cancellation before HTTP preflight or worker admission."""
        with radio_launch.launch_request_context(self, launch_id=launch_id) as launch:
            yield launch

    def launch_result(self, launch_id):
        """Read one application's launch outcome without doing launch work.

        A lost HTTP response never warrants another Play. The browser uses its
        original launch ID to adopt the result of the already admitted job.
        This lookup neither consults YouTube nor schedules any worker.
        """
        return radio_launch.read_launch_result(self, launch_id)

    def seed_playlist(self, seed_key=None, *, video_id=None, menu_id=None):
        """Save the clicked song as its one-song playlist and create it in YouTube.

        The creation is the shared bounded wait of every playlist-first launch
        (see first_song_playlist). After it, every command to the extension is
        one-way. Returns the saved playlist and occurrence identity.
        """
        return radio_launch.create_seed_playlist(
            self, seed_key=seed_key, video_id=video_id, menu_id=menu_id,
            create_first_song_fn=create_first_song_playlist,
        )

    def start(self, seed_video_id=None, local_date=None, menu_id=None, *, recording_key=None, playlist_id=None,
              intent=None, launch=None, seed_playback_id=None, seed_playlist_id=None):
        return radio_launch.start_radio(
            self, seed_video_id=seed_video_id, local_date=local_date, menu_id=menu_id,
            recording_key=recording_key, playlist_id=playlist_id, intent=intent, launch=launch,
            seed_playback_id=seed_playback_id, seed_playlist_id=seed_playlist_id,
        )

    @finalizer
    def _publish_recording_start(self, s, launch, intent, *, replaced=None):
        """Adopt one prepared launch without occupying the writer during creation."""
        return radio_launch.publish_recording_start(
            self, s, launch, intent, replaced=replaced, used_seed_menu_setting=USED_SEED_MENU,
        )

    @contextmanager
    def _launch_operation(self, cancelled):
        with radio_launch.launch_operation_guard(self, cancelled):
            yield

    def _delivery(self, s):
        return radio_transitions.delivery_for_session(self, s)

    def handle_playback_ended(self, **event):
        return radio_transitions.handle_playback_ended(self, **event)

    def bind_playback(self, playlist_id, occurrence_id, video_id, playback_id, intent):
        """Bind an explicit saved-occurrence Play to its existing app job.

        This command input is distinct from provider presentation. A later Play
        outside the playlist must keep the old job's intent stale; neither a
        heartbeat nor an app rotation may reclaim it. Validate the saved member
        on the caller's reader, then update only this current job under its lock.
        """
        return radio_transitions.bind_playback(self, playlist_id, occurrence_id, video_id, playback_id, intent)

    def rotate_recording(self, episode_id, occurrence_id, *, forward_only=False, observed_at=None, ending=None):
        """React to an app queue slot change, never to a provider contract.

        All audio sources use the shared queue's occurrence event. Once that
        slot changes, request the next saved append (and its one-way YouTube
        projection), refill the stream it came from, and replace any alternative
        whose song-transition deadline is due. These are independent worker
        jobs: neither model work nor extension execution holds this handler.

        Launch already requests preparation itself. This event is continuous
        queue maintenance, not a playing acknowledgement or launch handoff.
        Repeated presentation of the same slot is harmless. Provider metadata
        and completion state deliberately are not inputs to this operation.
        """
        return radio_transitions.rotate_recording(
            self, episode_id, occurrence_id,
            forward_only=forward_only, observed_at=observed_at, ending=ending,
        )

    @staticmethod
    def _recording_progress_finished(pending):
        try:
            pending.result()
        except Exception:
            logger.warning('Radio playback progress deferred', exc_info=True)

    def _save_recording_progress(self, s):
        return radio_transitions.save_recording_progress(self, s)

    def _end_occurrence(self, s, index, occurrence_id, unplayed, ending):
        return radio_transitions.end_occurrence(self, s, index, occurrence_id, unplayed, ending)

    def _prepared_recording_transition(self, episode_id, occurrence_id, *, unplayed, unplayed_reason, ending):
        return radio_transitions.prepared_recording_transition(
            self, episode_id, occurrence_id,
            unplayed=unplayed, unplayed_reason=unplayed_reason, ending=ending,
        )

    def recording_transition(self, episode_id, occurrence_id, *, advance, unplayed=False,
                             unplayed_reason=None, ending=None):
        """Serve the saved successor for an app-owned source transition.

        This read does not rotate the slot or infer a listen. Only concrete
        media failures may mark an unavailable occurrence; elapsed startup time
        and missing provider reports are not source failures.
        """
        return radio_transitions.recording_transition(
            self, episode_id, occurrence_id,
            advance=advance, unplayed=unplayed, unplayed_reason=unplayed_reason, ending=ending,
        )

    def recording_resume(self, playlist_id, episode_id, position):
        return radio_transitions.recording_resume(self, playlist_id, episode_id, position)

    def replay_start(self, launch):
        """Read the original result without reserving playback command order."""
        return radio_transitions.replay_start(self, launch)

    def _reserve_launch(self, launch, session):
        return radio_transitions.reserve_launch(self, launch, session)
