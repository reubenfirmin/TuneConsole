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
from uuid import uuid4
from types import SimpleNamespace

from yt_playlist.core import radio_journal
from yt_playlist.core.activity import activity_for, cancellable_work, check_stopping, WorkClosing
from yt_playlist.core.domain_lock import DomainLock
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_policy import RadioPolicy, SOURCE_IDENTITY
from yt_playlist.rec import choice_evidence, radio_tuning
from yt_playlist.web.radio_listening import RadioListening
from yt_playlist.web.radio_direction_jobs import RadioDirectionJobs
from yt_playlist.web.radio_playback import RadioPlayback
from yt_playlist.web.native_queue import native_queue_request
from yt_playlist.web.radio_persistence import RadioPersistence, encode, restore
from yt_playlist.web.radio_recording_playback import RecordingRadioPlayback
from yt_playlist.rec.radio_restored import RestoredCandidates
from yt_playlist.composition.music_api_composition import music_api
from yt_playlist.web.radio_preparation import RadioPreparation
from yt_playlist.web.radio_projection import saved_view, status_view
from yt_playlist.web.radio_state import LaunchAdmission, Phase
from yt_playlist.core.worker_coordinator import Again, BACKGROUND, INTERACTIVE, finalizer
from yt_playlist.web.first_song_playlist import create_first_song_playlist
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
        self.playback = RadioPlayback(ctx.bridge)
        self.policy = RadioPolicy(ctx.store, lambda: self.ctx.now_fn())
        self.listening = RadioListening(ctx.store, self.policy, self.lock, lambda: self.ctx.now_fn())
        self.direction_jobs = RadioDirectionJobs(self.work, self.listening,
            current=lambda s: self.session is s, published=self._recording_direction_published,
            notify=self._notify_ui)
        self.recordings = RecordingRadioPlayback(ctx.store, lambda: music_api(ctx), self.policy,
                                                 lambda: ctx.now_fn(), self._schedule_recording_directions,
                                                 self._dispatch_recording_boundary, operation=self.operation,
                                                 lock=self.lock)
        self.preparation = RadioPreparation(ctx.store, self.policy, self.work, lambda: self.ctx.now_fn())
        self.preparing = False
        self.checked_checkpoint = False
        self.launch_requests = {}
        self.launch_results = OrderedDict()
        self.launch_receipts = OrderedDict(self.persistence.launch_receipts())
        self.cancelled_launches = OrderedDict()
        self._background_steps = {}
        self._recording_fills = set()
        self._recording_fill_pending = set()

    def _schedule_steps(self, name, steps, *, parallel=False):
        self._background_steps[name] = steps
        self.work.schedule(name, lambda: self._advance_steps(name), parallel=parallel)

    def _advance_steps(self, name):
        steps = self._background_steps.get(name)
        if steps is None:
            return
        try:
            return Again(next(steps))
        except StopIteration:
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
            self._recording_fills.clear()
            self._recording_fill_pending.clear()
        if s:
            self.direction_jobs.cancel(s)
            self.work.coordinator.cancel(f'radio-queue-{id(s)}')
            self.work.coordinator.cancel(f'radio-publish-{id(s)}')
            self.work.coordinator.cancel(f'radio-fill-{id(s)}')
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

    def record_rating(self, recording, status, at):
        # A local dislike can advance the queue before its rating write finishes.
        with self.lock:
            s = self.session
            if not self._is_current(s) or at < s.started_at:
                return
            visit = next((event for event in reversed(s.journal) if event['kind'] == 'slot'
                          and event['at'] is not None and event['at'] <= at), None)
            if visit and visit['recording'] == recording:
                s.journal.append(dict(kind='rating', at=at, recording=recording, status=status))

    def prepare(self):
        """Schedule preparation without waiting on session work or browser replies."""
        if self.ctx.store.activity_paused:
            return
        # Opening the panel can request a warm-up. Keep this request short;
        # neither a provider report nor its absence schedules the worker.
        if not self.lock.acquire(blocking=False):
            return
        try:
            if self.session and (self.session.monitoring or self.session.stopped_by_user):
                return
            settled = (self.session and (self.session.monitoring or self.session.stopped_by_user
                        or not self._is_current(self.session))) or (
                        self.session is None and self.checked_checkpoint)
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
        # Older saved offers may have a durable choice receipt without the
        # separate used-menu pointer. Recover that receipt before projecting an
        # active saved job, whose panel intentionally omits the starter grid.
        menu_id, tracks = self._seed_offer(store)
        state = self.state(reader=reader)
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
            s = self.session
            restored_active = bool(
                s and not s.stopped_by_user and not s.monitoring
                and self._is_current(s) and self.work.accepting
            )
            if restored_active:
                s.stop = threading.Event()
                if s.playback_intent is None:
                    s.playback_intent = self.ctx.bridge.current_playback_intent()
                self._start_monitor(s)
                if s.position >= 0:
                    self._schedule_recording_directions(s)
        if restored_active:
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
        bridge = getattr(self.ctx, 'bridge', None)
        if bridge is None or not bridge.connected:
            return False
        if hasattr(bridge, 'player_snapshot'):
            playing, seen, *_ = bridge.player_snapshot()
        else:
            playing = dict(bridge.now_playing) if bridge.now_playing is not None else None
            seen = getattr(bridge, 'now_playing_seen_at', None)
        if (not playing or seen is None or time.monotonic() - seen > 8
                or not playing.get('output_ready') or playing.get('paused')
                or playing.get('ended') or playing.get('muted') or playing.get('tab_muted')
                or playing.get('brand_known') is not True):
            return False
        with self.lock:
            if s is not self.session or not self._is_current(s):
                return False
            episode_id = s.episode_id
            local_id = s.local_id
            current_position = s.position
            intent = s.playback_intent
            last_rotation_at = getattr(s, 'last_rotation_at', 0.0)
        if (intent is not None and hasattr(bridge, 'playback_intent_current')
                and not bridge.playback_intent_current(intent)):
            return False
        if last_rotation_at > 0 and seen <= last_rotation_at:
            return False
        account = resolve_identity(self.ctx.store, playing.get('brand_id') or '')
        if account is None:
            return False
        entry = self.recordings.observed_entry(s, playing, account)
        if entry is None:
            return False
        occurrence_id = entry.get('occurrenceId')
        if occurrence_id is None:
            return False
        playlist = self.ctx.store.playlists.device_playlist(local_id)
        rows = playlist['entries'] if playlist else ()
        index = next((i for i, row in enumerate(rows) if row['id'] == occurrence_id), None)
        if index is None or index <= current_position:
            return False
        # Never let a YouTube-only progression silently skip over a local-audio
        # occurrence or hijack playback while the active slot is local audio.
        start = max(0, current_position)
        if index > start:
            intervening = self.recordings.entries(s, position=start, count=index - start, playlist=playlist)
            if any(item.get('source') == 'local' for item in intervening):
                return False
        result = self.rotate_recording(episode_id, occurrence_id, forward_only=True, observed_at=seen)
        return bool(result.get('changed'))

    def _monitor_recordings(self, s):
        """Maintain the application's job and reconcile live YouTube progress.

        Restoring rejoins preparation without another Play. Provider work and
        catalog calculations stay on workers; confirmed live YouTube playback
        on the session's mirror playlist can advance forward rotation even
        without an open TuneConsole tab.
        """
        def cancelled():
            return s.stop.is_set() or s is not self.session or not self.work.accepting

        try:
            while not cancelled():
                yield 2
                s.wake.clear()
                if cancelled():
                    break
                try:
                    with self.lock:
                        needs_seed_plan = (not s.directions_initial_requested and s.directions is not None
                                           and not any(s.directions.slots))
                    if needs_seed_plan:
                        # Recover the requested preparation after restart even
                        # if this app never received a now-playing event.
                        self._schedule_recording_directions(s)
                    with self.work.worker_run('radio_session'), cancellable_work(cancelled):
                        self._observe_recording_progress(s)
                        self._sync_recording_queue(s)
                        self._maintain_recordings(s)
                        self._refresh_now(s)
                        self.persistence.save_if_dirty(s)
                except WorkClosing:
                    if cancelled():
                        break
                except Exception:
                    logger.warning('Radio recording maintenance deferred', exc_info=True)
        finally:
            with self.lock:
                s.monitoring = False

    def _maintain_recordings(self, s):
        """Refresh useful session evidence on the recurring application reader.

        Enrichment, accumulated feedback and newly published group pools are
        independent of player callbacks. Capture rows briefly, calculate without
        domain locks, and merge by recording identity so saved audio stays fixed.
        """
        if not self.work.coordinator.current:
            return self.work.start_worker(lambda: self._maintain_recordings(s),
                                          worker='radio_session').result()
        now = time.monotonic()
        with self.lock:
            if s is not self.session or s.stop.is_set() or s.directions is None:
                return
            source = s.candidates
            metadata_due = bool(s.seen_menus and now - s.metadata_checked_at >= 6)
            upgrade_due = (getattr(source, 'model_ready', True) and not source.modes
                           and now - s.candidates_checked_at >= 6)
            feedback_due = now - s.feedback_checked_at >= 6
            if not metadata_due and not upgrade_due and not feedback_due:
                return
            if metadata_due:
                s.metadata_checked_at = now
            if upgrade_due:
                s.candidates_checked_at = now
            if feedback_due:
                s.feedback_checked_at = now
            view = replace(s.candidate_view(), directions=s.directions.snapshot(),
                           selected=deepcopy(tuple(s.tracks)))
            history = deepcopy(s.history_view())
            active = view.directions.active
            branch = view.directions.slots[active]
            selected = (active, branch['id'] if branch else None)
            feedback_context = s.feedback_context()
        if feedback_due:
            self._publish_recording_feedback(s, source, self.preparation.feedback(view, feedback_context))
        if metadata_due:
            result = self.preparation.metadata(view, history, active)
            if result is not None:
                self._publish_recording_metadata(s, source, result)
        if upgrade_due:
            upgrade = self.preparation.upgrade(view, history, RadioCandidates)
            if upgrade is not None:
                swapped = [False]
                try:
                    self._publish_recording_upgrade(s, source, selected, upgrade, swapped=swapped)
                finally:
                    if swapped[0]:
                        source.close()
                    else:
                        upgrade.candidates.close()

    @finalizer
    def _publish_recording_feedback(self, s, source, result):
        """Merge one reader sample; completed streams remain useful work.

        Feedback requests the next independent pass. It never rewinds a saved
        queue, changes its current song, or waits for extension execution.
        """
        persist = False
        with self.operation, self.lock:
            if s is not self.session or s.stop.is_set() or s.candidates is not source:
                return
            # Restored menus can serve saved songs before model construction.
            # Do not accidentally load the full catalog on the writer. A later
            # model construction reads current exclusions itself.
            model = source._model if isinstance(source, RestoredCandidates) else source
            if model is not None:
                model.eligibility_at = max(model.eligibility_at, result.eligibility_at)
                model.blocked, model.muted = set(result.blocked), set(result.muted)
            s.accept_feedback(result.update)
            if result.update.changed:
                self.direction_jobs.request(s)
                persist = True
        if persist:
            self._persist(s)
            self._notify_ui()

    @finalizer
    def _publish_recording_metadata(self, s, source, result):
        persist = False
        with self.operation, self.lock:
            if s is not self.session or s.stop.is_set() or s.candidates is not source:
                return
            metadata = {track['key']: track for track in result.tracks}
            # A catalog representative may use different audio after enrichment.
            # The saved occurrence and deliberate source choice remain authoritative.
            cached = [source.by_key[key] for key in metadata if key in source.by_key]
            rows = [*s.tracks, *s.heard, *cached,
                    *(track for branch in s.directions.slots if branch
                      for track in (branch['anchor'], *branch['tracks']))]
            changed = False
            for row in rows:
                values = metadata.get(row['key'])
                if values is None:
                    continue
                values = {key: value for key, value in values.items() if key not in SOURCE_IDENTITY}
                changed |= any(row.get(key) != value for key, value in values.items())
                row.update(deepcopy(values))
            if hasattr(source, 'axes'):
                source.axes.update(result.axes)
            if changed:
                if hasattr(source, 'affinities'):
                    source.affinities.clear()
                s.metadata_revision += 1
            rejected = set(result.rejected) - s.metadata_rejected
            s.metadata_rejected.update(result.rejected)
            if rejected:
                s.directions.blocked.update(rejected)
                s.feedback_dirty = True
                self.direction_jobs.request(s)
            persist = changed or bool(rejected)
        if persist:
            self._persist(s)
            self._notify_ui()

    @finalizer
    def _publish_recording_upgrade(self, s, source, selected, upgrade, *, swapped=None):
        with self.operation, self.lock:
            if s is not self.session or s.stop.is_set() or s.candidates is not source:
                return False
            active = s.directions.active
            branch = s.directions.slots[active]
            # A concrete explicit stream choice owns its branch. Do not adopt a
            # candidate handoff prepared for a different active choice.
            if selected != (active, branch['id'] if branch else None):
                return False
            self.direction_jobs.cancel(s)
            directions = s.directions.snapshot()
            directions.candidates = upgrade.candidates
            prepared = upgrade.directions.slots[active]
            if branch is not None and prepared is not None:
                directions.slots[active]['cluster_id'] = prepared['cluster_id']
                directions.slots[active]['label'] = prepared['label']
            # Calculation already hydrated these rows. Retaining newer committed
            # metadata here is a dictionary merge, never catalog/provider work.
            for track in (*s.tracks, *s.heard):
                upgrade.candidates.by_key[track['key']] = track
                if video := track.get('video_id'):
                    upgrade.candidates.by_video[video] = track
            s.candidates, s.directions = upgrade.candidates, directions
            if swapped is not None:
                swapped[0] = True
            self.direction_jobs.request(s, force=True, slots=[slot for slot in range(4) if slot != active])
        self._persist(s)
        self._notify_ui()
        return True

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
        store = self.ctx.store if reader is None else reader
        stored = store.radio_catalog.recording_details([t['key'] for t in history])
        durations = store.tracks.durations_for_videos(list({t['video_id'] for t in history if t.get('video_id')}))
        return [{**t, **stored.get(t['key'], {}),
                 'duration': durations[t['video_id']] if t.get('video_id') in durations
                 else stored.get(t['key'], {}).get('duration', t.get('duration'))} for t in history]

    def stop(self, *, launch_id=None, episode_id=None, ending=None):
        if episode_id is not None:
            with self.lock:
                # Replacing this episode's audio must not cancel a newer Start.
                s = self.session
                if s is None or s.episode_id != episode_id or s.phase == Phase.STOPPED:
                    return {"ok": True, **self.status()}
                if ending:
                    radio_journal.finish(s.journal, at=self.ctx.now_fn(), **ending)
                s.request_stop(reason='playback_handoff')
                self.direction_jobs.cancel(s)
                self._recording_fills.discard(id(s))
                self._recording_fill_pending.discard(id(s))
                self.work.coordinator.cancel(f'radio-fill-{id(s)}')
                if not s.monitoring:
                    s.move(Phase.STOPPED)
            self.work.submit(self._persist, s)
            self._notify_ui(playback=True)
            return {"ok": True, **self.status()}
        cancelled_any = False
        with self.lock:
            if launch_id is not None:
                # A Cancel can overtake its Start on the network. Keep a bounded
                # receipt beyond the browser's 45-second launch deadline so that
                # delayed admission cannot create a session after cancellation.
                self._expire_cancelled_launches()
                self.cancelled_launches[launch_id] = time.monotonic()
                self.cancelled_launches.move_to_end(launch_id)
                while len(self.cancelled_launches) > 256:
                    self.cancelled_launches.popitem(last=False)
            for request, launch in self.launch_requests.items():
                if launch_id is None or launch.launch_id == launch_id:
                    if not request.is_set():
                        cancelled_any = True
                    request.set()
            if launch_id is None:
                self.tuning_serial = self.reserve_action()
        with self.lock:
            s = self.session
            if s and (launch_id is None or s.launch_id == launch_id):
                if s.phase == Phase.STOPPED:
                    if cancelled_any:
                        self._notify_ui(playback=True)
                    return {"ok": True, **self.status()}
                s.request_stop(reason='cancel_launch' if launch_id else 'stop_request')
                self.direction_jobs.cancel(s)
                self._recording_fills.discard(id(s))
                self._recording_fill_pending.discard(id(s))
                self.work.coordinator.cancel(f'radio-fill-{id(s)}')
                if not s.monitoring:
                    s.move(Phase.STOPPED)
            else:
                s = None
        if s:
            # Stop is live cancellation; only its checkpoint needs the writer.
            # Never restore a session or borrow the writer in this request.
            self.work.submit(self._persist, s)
            self._notify_ui(playback=True)
        else:
            if cancelled_any:
                self._notify_ui(playback=True)
            with self.ctx.store.read_view() as reader:
                saved = self.persistence.view(reader)
            if saved and (launch_id is None or saved.get('launch_id') == launch_id):
                # Identify the saved episode now. A newer Start can publish
                # before this command runs and must not inherit the old Stop.
                saved_episode_id = saved['episode_id']
                def stop_saved():
                    self.persistence.stop_saved(launch_id, episode_id=saved_episode_id)
                    self._notify_ui(playback=True)
                self.work.submit(stop_saved)
        return {"ok": True, **self.status()}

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
                return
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
        self._notify_ui()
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
                    self._wake(current)
                    self._schedule_recording_queue(current)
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
                prepared = self.recordings.prepare_tuning(s, values)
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
                self.direction_jobs.cancel(s)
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
                self.direction_jobs.request(s, force=True)
        if truncated and s is self.session and self._is_current(s) and self.work.accepting:
            self._schedule_recording_queue(s)
            self.work.schedule(f'radio-publish-{id(s)}', lambda: self._sync_recording_queue(s),
                               priority=BACKGROUND, parallel=True)
        # Retrying the same controls must still repair an earlier failed
        # checkpoint write. The live model may already hold those values;
        # preparation returning None does not establish durable storage.
        self._persist(s)
        self._wake(s)
        self._notify_ui()
        return True, retired_candidates

    def _expire_cancelled_launches(self):
        cutoff = time.monotonic() - 120
        while self.cancelled_launches and next(iter(self.cancelled_launches.values())) < cutoff:
            self.cancelled_launches.popitem(last=False)

    @contextmanager
    def launch_request(self, launch_id=None):
        """Reserve cancellation before HTTP preflight or worker admission."""
        with self.lock:
            launch = LaunchAdmission(launch_id, requested_at=self.ctx.now_fn())
            self._expire_cancelled_launches()
            if launch_id in self.cancelled_launches:
                launch.cancelled.set()
            else:
                pending = (next((request for request in self.launch_requests.values()
                                 if request.launch_id == launch_id), None) if launch_id is not None else None)
                if pending is not None:
                    launch = replace(pending, replay=True)
                elif launch_id in self.launch_receipts:
                    launch.replay = True
                    launch.finished.set()
                else:
                    # A distinct Start supersedes Apply before its worker runs.
                    self.tuning_serial = self.reserve_action()
            owns_request = not launch.replay
            if owns_request:
                self.launch_requests[launch.cancelled] = launch
        if owns_request:
            self._notify_ui(playback=True)
        try:
            yield launch
        finally:
            if owns_request:
                with self.lock:
                    self.launch_requests.pop(launch.cancelled, None)
                    launch.finished.set()
                    if launch.launch_id is not None:
                        self.launch_results[launch.launch_id] = launch
                        # Recent failed/cancelled jobs need read-only HTTP
                        # recovery too; successful launches also have a saved
                        # receipt. This is application job state, not an
                        # extension receipt or playback confirmation.
                        while len(self.launch_results) > 64:
                            self.launch_results.popitem(last=False)
                self._notify_ui(playback=True)

    def launch_result(self, launch_id):
        """Read one application's launch outcome without doing launch work.

        A lost HTTP response never warrants another Play. The browser uses its
        original launch ID to adopt the result of the already admitted job.
        This lookup neither consults YouTube nor schedules any worker.
        """
        with self.lock:
            result = {'launch_id': launch_id, 'pending': False}
            if launch_id in self.cancelled_launches:
                return {**result, 'ok': False, 'cancelled': True}
            launch = next((item for item in self.launch_requests.values()
                           if item.launch_id == launch_id), self.launch_results.get(launch_id))
            if launch is not None:
                if launch.cancelled.is_set():
                    return {**result, 'ok': False, 'cancelled': True}
                if not launch.finished.is_set():
                    return {**result, 'pending': True}
                if launch.error is not None:
                    return {**result, 'ok': False}
                if launch.result is not None:
                    return {**launch.result, **result}
            episode = self.launch_receipts.get(launch_id)
            s = self.session
            if s is not None and s.launch_id == launch_id and episode == s.episode_id:
                if s.stop.is_set() or s.stopped_by_user:
                    return {**result, 'ok': False, 'cancelled': True}
                state = self.status()
                target = SimpleNamespace(local_id=s.local_id, episode_id=s.episode_id)
            elif s is not None or episode is None:
                return {**result, 'ok': False, 'unknown': True}
            else:
                state = target = None
        if target is None:
            # A committed receipt survives process restart. Project its saved
            # checkpoint directly: join() would adopt a session and start work
            # merely because the browser is reconciling a lost HTTP response.
            with self.ctx.store.read_view() as reader:
                saved = self.persistence.view(reader)
            if (not saved or not saved.get('app_owned') or saved.get('launch_id') != launch_id
                    or saved.get('episode_id') != episode):
                return {**result, 'ok': False, 'unknown': True}
            if saved.get('stopped') or saved.get('halted'):
                return {**result, 'ok': False, 'cancelled': True}
            state = saved_view(saved, active=True)
            target = SimpleNamespace(local_id=saved['local_id'], episode_id=episode)
        # Resolve the entire already saved queue outside the live-state lock.
        # A receipt does not retain the original seed input; truncating this to
        # one row would drop a playlist seed's remaining occurrences on recovery.
        entries = self.recordings.entries(target, position=0)
        with self.lock:
            if launch_id in self.cancelled_launches or s is not None and s.stop.is_set():
                return {**result, 'ok': False, 'cancelled': True}
            if self.session is not s:
                return {**result, 'ok': False, 'unknown': True}
        return {**state, **result, 'ok': True, 'entries': entries}

    def seed_playlist(self, seed_key=None, *, video_id=None, menu_id=None):
        """Save the clicked song as its one-song playlist and create it in YouTube.

        The creation is the shared bounded wait of every playlist-first launch
        (see first_song_playlist). After it, every command to the extension is
        one-way. Returns the saved playlist and occurrence identity.
        """
        saved = self.work.start_worker(
            lambda: self.recordings.save_seed_playlist(seed_key, video_id=video_id, menu_id=menu_id),
            worker='radio_launch', priority=INTERACTIVE).result()
        create_first_song_playlist(self.work, self.ctx.store.playlists,
                                   lambda: self.ctx.client_provider() or {}, saved['playlist_id'])
        return saved

    def start(self, seed_video_id=None, local_date=None, menu_id=None, *, recording_key=None, playlist_id=None,
              intent=None, launch=None, seed_playback_id=None, seed_playlist_id=None):
        if not self.work.coordinator.current:
            # Keep CLI/local service callers on the same preparation boundary.
            # In particular, publication must acquire the writer before any
            # operation lock, just as it does for an admitted browser launch.
            return self.work.start_worker(lambda: self.start(seed_video_id, local_date, menu_id,
                recording_key=recording_key, playlist_id=playlist_id, intent=intent, launch=launch,
                seed_playback_id=seed_playback_id, seed_playlist_id=seed_playlist_id),
                worker='radio_launch', priority=INTERACTIVE).result()
        with (nullcontext(launch) if launch is not None else self.launch_request()) as launch:
            if launch.replay:
                return self.replay_start(launch)
            jobs = getattr(self.ctx, 'background_jobs', None)
            if intent is None and not launch.cancelled.is_set():
                requested = (jobs.requested_playback(seed_playback_id,
                    self.ctx.bridge.current_playback_intent()) if jobs is not None else None)
                intent = requested.intent if requested is not None else self.ctx.bridge.begin_playback_intent()
            started, replaced = None, [None]
            try:
                with cancellable_work(launch.cancelled.is_set):
                    if self.seed_menu_is_stale(menu_id):
                        return {'ok': False, 'refresh_seeds': True}
                    # Version/source selection and playlist composition belong
                    # to the reader job. Their own bounded save finalizers must
                    # be able to acquire the writer without an operation lock.
                    s = self.recordings.start(recording_key, video_id=seed_video_id, playlist_id=playlist_id,
                                              menu_id=menu_id, local_date=local_date,
                                              seed_started=bool(seed_playback_id),
                                              adopt_playlist_id=seed_playlist_id)
                    s.seed_playback_id, s.playback_intent = seed_playback_id, intent
                    if launch.requested_at is not None:
                        s.started_at = s.journal[0]['at'] = launch.requested_at
                    requested = jobs.requested_playback(seed_playback_id, intent) if jobs is not None else None
                    if requested is not None:
                        s.seed_video_id = requested.video_id
                    started, s.stop = s, launch.cancelled
                    accepted, _ = self._publish_recording_start(s, launch, intent, replaced=replaced)
                    if not accepted:
                        return {'ok': False, **self.status()}
                    # The saved checkpoint identifies this ordinary playlist
                    # as On Air for the shared source policy. Resolve its
                    # entries afterward, still on the reader and outside the
                    # publication lock; do not resolve an unowned playlist.
                    entries = self.recordings.entries(s, count=None if playlist_id is not None else 1)
                    result = {'ok': True, **self.status(), 'entries': entries}
                # The explicit launch owns preparation. Do not put an output
                # wait or /radio/playing report here: the extension executes
                # independently, including when no playback reports arrive.
                self._schedule_recording_directions(s)
                if not s.monitoring:
                    self._start_monitor(s)
                return result
            except WorkClosing:
                launch.cancelled.set()
                return {'ok': False, 'reason': 'Stopped during start.', **self.status()}
            finally:
                if replaced[0] is not None:
                    replaced[0].candidates.close()
                if started is not None and self.session is not started:
                    started.candidates.close()

    @finalizer
    def _publish_recording_start(self, s, launch, intent, *, replaced=None):
        """Adopt one prepared launch without occupying the writer during creation."""
        with self._launch_operation(launch.cancelled), cancellable_work(launch.cancelled.is_set):
            # A later explicit Play owns the player even if this earlier save
            # completed successfully. Duplicate launch requests share admission
            # and replay the same receipt instead of publishing another session.
            if not self.ctx.bridge.playback_intent_current(intent):
                jobs = getattr(self.ctx, 'background_jobs', None)
                requested = (jobs.requested_playback(s.seed_playback_id,
                    self.ctx.bridge.current_playback_intent()) if jobs is not None else None)
                if requested is None:
                    return False, None
                # The seed request and preparation are independent HTTP jobs.
                # If Play arrived later, its exact app token identifies this
                # same action; unrelated newer Play remains authoritative.
                s.playback_intent = intent = requested.intent
                s.seed_video_id = requested.video_id
            if not self._reserve_launch(launch, s):
                return False, None
            with self.lock:
                check_stopping()
                previous, self.session = self.session, s
                s.launch_id = launch.launch_id
                if previous:
                    # A final local observation may still be waiting for its
                    # checkpoint when the new session takes ownership.
                    self.persistence.replaced = (previous.episode_id, previous.journal)
                    if replaced is not None:
                        replaced[0] = previous
                    previous.request_stop(reason='replacement_session')
                    self.direction_jobs.cancel(previous)
                    self._recording_fills.discard(id(previous))
                    self._recording_fill_pending.discard(id(previous))
                    self.work.coordinator.cancel(f'radio-fill-{id(previous)}')
            self._persist(s)
            # A playlist seed retains unavailable leading occurrences, while
            # its initial choice belongs to the first playable seed. Reconcile
            # can therefore make selected[0] a different saved recording.
            # At publication this newly created job has exactly its seed choice;
            # direction choices are added only by later explicit selections.
            choice = next(iter(s.choices.values()))
            if choice['menu_id'] != 'direct':
                self.used_seed_menu = choice['menu_id']
                self.ctx.store.settings.set_setting(USED_SEED_MENU, choice['menu_id'])
                self.listening.record_seed_choice(choice['menu_id'], choice['option_id'],
                                               s.episode_id, self.ctx.now_fn())
            self._notify_ui(playback=True)
            return True, previous

    @staticmethod
    def _launch_window_filled(s):
        tracks = getattr(s, 'tracks', None)
        if tracks is None:
            return True
        return len(tracks) >= max(0, getattr(s, 'position', 0)) + 3

    def _schedule_recording_directions(self, s):
        with self.lock:
            if s.stop.is_set() or s is not self.session or not self.work.accepting:
                return
            s.directions_initial_requested = True
            active = s.directions.active if s.directions is not None else None
            initial_launch = bool(
                s.directions is not None
                and active is not None
                and s.directions.slots[active] is None
                and not self._launch_window_filled(s)
            )
        if initial_launch:
            # Prepare the active stream first and defer alternatives until it
            # publishes, tracks 2-3 are saved, and YouTube publish is dispatched.
            self.direction_jobs.request(s, defer_replacements=True)
            return
        self.direction_jobs.request(s)
        self._schedule_recording_fill(s)

    def _recording_direction_published(self, s, slot):
        """Checkpoint active or final stream publication to avoid per-slot write amplification."""
        with self.lock:
            if s is not self.session or s.stop.is_set():
                return
            is_active = bool(s.directions and slot == s.directions.active)
            should_persist = is_active or not s.directions_pending
            filled = self._launch_window_filled(s)
        try:
            if should_persist:
                self._persist(s)
        finally:
            if is_active:
                if filled:
                    self.direction_jobs.release_replacements(s)
                self._schedule_recording_fill(s)
            self._notify_ui()

    def _schedule_recording_fill(self, s):
        with self.lock:
            if (s is not self.session or s.stop.is_set() or not self.work.accepting
                    or self.direction_jobs.active_replacing(s)):
                return
            key = id(s)
            if key in self._recording_fills:
                self._recording_fill_pending.add(key)
                return
            self._recording_fills.add(key)
        try:
            self.work.schedule(f'radio-fill-{id(s)}', lambda: self._fill_recording_queue(s),
                               priority=BACKGROUND, parallel=True)
        except WorkClosing:
            with self.lock:
                self._recording_fills.discard(key)
                self._recording_fill_pending.discard(key)
        except RuntimeError:
            with self.lock:
                self._recording_fills.discard(key)
                self._recording_fill_pending.discard(key)
            if self.work.accepting:
                raise
        except BaseException:
            with self.lock:
                self._recording_fills.discard(key)
                self._recording_fill_pending.discard(key)
            raise

    def _fill_recording_queue(self, s):
        """Save current plus two without waiting for alternative streams."""
        cancelled = lambda: (s is not self.session or s.stop.is_set()
                             or not self.work.accepting or self.direction_jobs.active_replacing(s))
        try:
            if cancelled():
                return
            with self.work.worker_run('radio_queue_refill'), cancellable_work(cancelled):
                if self._fill_recording_forward(s, max(0, s.position)) and not cancelled():
                    self._persist(s)
                    self._notify_ui()
        finally:
            with self.lock:
                self._recording_fills.discard(id(s))
                again = id(s) in self._recording_fill_pending
                self._recording_fill_pending.discard(id(s))
            if again and not cancelled():
                self._schedule_recording_fill(s)
            elif not cancelled():
                # Release deferred Streams 2-4 even after a partial 1-track fill,
                # zero-track fill, or transient fill/persist error.
                self.direction_jobs.release_replacements(s)

    @contextmanager
    def _launch_operation(self, cancelled):
        while not self.operation.acquire(timeout=.05):
            if cancelled.is_set():
                raise WorkClosing('Radio launch stopped')
        try:
            if cancelled.is_set():
                raise WorkClosing('Radio launch stopped')
            yield
        finally:
            self.operation.release()

    def _fill_recording_forward(self, s, position):
        # Confirmed source failures can precede the next playing observation.
        # Replenish beyond those saved attempts without moving heard history.
        position = max(position, max((index for index, track in enumerate(s.tracks)
                                     if track.get('unplayed')), default=position))
        saved_count = len(s.tracks)
        self.recordings.fill_forward(s, position)
        return len(s.tracks) > saved_count

    def _dispatch_recording_boundary(self, s):
        """Schedule queue composition after a short saved-playlist finalizer.

        This callback is also called by append/select while holding the writer.
        Source resolution belongs on a reader; no provider or browser reply
        can keep the frontend queue occupied here.
        """
        with self.lock:
            if s is not self.session or s.stop.is_set() or not self.work.accepting:
                return
            filled = self._launch_window_filled(s)
        self._schedule_recording_queue(s)
        self.work.schedule(f'radio-publish-{id(s)}', lambda: self._sync_recording_queue(s),
                           priority=BACKGROUND, parallel=True)
        # Release deferred Streams 2-4 only once the initial 2-track window
        # is saved and YouTube publish is scheduled ahead of/parallel to them.
        if filled:
            self.direction_jobs.release_replacements(s)
        # Appending changes which preview recordings are already scheduled.
        # Route this ordinary event back through preparation; no timer or
        # track-count detector is needed to discover consumed previews.
        self.direction_jobs.request(s, defer_replacements=not filled)

    def _schedule_recording_queue(self, s):
        """Deliver the one-way desired native queue on INTERACTIVE without provider I/O."""
        if s is self.session and not s.stop.is_set() and self.work.accepting:
            self.work.schedule(f'radio-queue-{id(s)}', lambda: self._send_recording_queue(s),
                               priority=INTERACTIVE)

    def _recording_queue_request(self, s, mirror):
        if (s is not self.session or s.stop.is_set() or
                s.playback_intent is not None and
                not self.ctx.bridge.playback_intent_current(s.playback_intent)):
            return None
        request = native_queue_request(self.ctx, s.local_id, mirror=mirror)
        if request is None:
            return None
        # Describe the requested seed, not observed output. The extension owns
        # execution against its document/player; no now-playing event or native
        # queue readback may authorize this command or hold up preparation.
        with self.lock:
            video_id, playback_id = s.seed_video_id, s.seed_playback_id
        if video_id is None and playback_id:
            # A seed-only service caller has no preceding explicit /play.
            entry = self.recordings.entries(s, position=0, count=1)[0]
            video_id = entry.get('videoId') if entry.get('source') == 'youtube' else None
        seed = (video_id, playback_id) if video_id and playback_id else None
        return replace(request, seed_playback=seed)

    def bind_playback(self, playlist_id, occurrence_id, video_id, playback_id, intent):
        """Bind an explicit saved-occurrence Play to its existing app job.

        This command input is distinct from provider presentation. A later Play
        outside the playlist must keep the old job's intent stale; neither a
        heartbeat nor an app rotation may reclaim it. Validate the saved member
        on the caller's reader, then update only this current job under its lock.
        """
        with self.lock:
            s = self.session
            if s is None or s.local_id != playlist_id or s.stop.is_set() or s.stopped_by_user:
                return False
        occurrence = self.ctx.store.playlists.device_playlist_entry(playlist_id, occurrence_id)
        if (occurrence is None or self.ctx.store.tracks.recording_for_source(video_id)
                != occurrence['recording_id']):
            return False
        with self.lock:
            if (s is not self.session or s.stop.is_set() or s.stopped_by_user
                    or not self.ctx.bridge.playback_intent_current(intent)):
                return False
            s.playback_intent = intent
            s.seed_video_id, s.seed_playback_id = video_id, playback_id
            s.last_rotation_at = time.monotonic()
        # These independent jobs only persist app intent and publish the saved
        # desired queue. The normal app slot event still owns rotation/refill.
        self.work.submit(self._persist, s)
        self._schedule_recording_queue(s)
        self.work.schedule(f'radio-publish-{id(s)}', lambda: self._sync_recording_queue(s), parallel=True)
        return True

    def _send_recording_queue(self, s, mirror=None):
        with self.lock:
            intent = s.playback_intent
            previous = getattr(s, 'queue_command', None)
        mirror = mirror or self.ctx.store.playlists.mirror_state(s.local_id)
        if mirror and (request := self._recording_queue_request(s, mirror)) is not None:
            # Deduplicate by our own published command. A missing extension
            # reply is deliberately irrelevant: commands have no replies.
            if previous != request and self.playback.dispatch(request, intent=intent):
                with self.lock:
                    if intent == s.playback_intent:
                        s.queue_command = request
            return request

    def handle_playback_ended(self, *, video_id, playlist='', playback_id=None,
                              brand_id='', brand_known=False):
        """Respond to extension playback_ended by dispatching desired next/queue state."""
        with self.lock:
            s = self.session
            if s is None or not self._is_current(s):
                return False
            local_id = s.local_id
            intent = s.playback_intent
            seed_video_id, seed_playback_id = s.seed_video_id, s.seed_playback_id
            position = s.position
        if intent is not None and not self.ctx.bridge.playback_intent_current(intent):
            return False
        mirror = self.ctx.store.playlists.mirror_state(local_id)
        if not mirror or not mirror.get('provider_playlist_id'):
            return False
        provider_playlist = mirror['provider_playlist_id']
        playlist_matches = (playlist == provider_playlist) or (
            not playlist and playback_id and playback_id == seed_playback_id and video_id == seed_video_id
        )
        if not playlist_matches:
            return False
        request = self._recording_queue_request(s, mirror)
        if request is None:
            return False
        if request.advance_from is not None:
            expected_brand = request.advance_from[1]
            if not brand_known or brand_id != expected_brand:
                return False
        groups = request.video_id_groups or tuple((vid,) for vid in request.video_ids)
        matches = [i for i, group in enumerate(groups) if video_id in group]
        if not matches:
            return False
        if len(matches) == 1:
            ended_index = matches[0]
        elif position in matches:
            ended_index = position
        else:
            ended_index = next((i for i in matches if i >= max(0, position)), matches[-1])
        if ended_index in request.local_after:
            return False
        next_index = ended_index + 1
        if next_index >= len(request.video_ids):
            return False
        next_video = request.video_ids[next_index]
        enforced = replace(request, enforce_next=(next_video, next_index, video_id))
        sent = self.playback.dispatch(enforced, intent=intent)
        if sent:
            with self.lock:
                if s is self.session and intent == s.playback_intent:
                    s.queue_command = enforced
            logger.info(
                'Radio playback ended; enforcing next song: playlist=%s ended=%s next=%s index=%d',
                provider_playlist, video_id, next_video, next_index,
            )
        return sent

    def _send_recording_membership(self, s, mirror):
        """One-way delivery of the saved playlist's songs; non-blocking single-flight."""
        with self.lock:
            if getattr(s, 'membership_publishing', False):
                s.membership_dirty = True
                return None
            s.membership_publishing = True
            s.membership_dirty = False
        try:
            mirror = self.ctx.store.playlists.mirror_state(s.local_id) or mirror
            while not s.stop.is_set():
                with self.lock:
                    s.membership_dirty = False
                key = (mirror['provider_playlist_id'], mirror['local_revision'])
                if mirror['provider_playlist_id'] and getattr(s, 'membership_command', None) == key:
                    with self.lock:
                        if not getattr(s, 'membership_dirty', False):
                            s.membership_publishing = False
                            return mirror
                        s.membership_dirty = False
                    mirror = self.ctx.store.playlists.mirror_state(s.local_id) or mirror
                    continue
                sent = self.ctx.store.playlists.publish_membership(s.local_id, self.ctx.client_provider() or {})
                if not sent:
                    return mirror
                # Stamp only the revision that publish_membership actually dispatched;
                # a concurrent append can advance local_revision while sending.
                s.membership_command = sent
                latest = self.ctx.store.playlists.mirror_state(s.local_id) or mirror
                if not latest['provider_playlist_id'] or (latest['provider_playlist_id'], latest['local_revision']) == sent:
                    with self.lock:
                        if not getattr(s, 'membership_dirty', False):
                            s.membership_publishing = False
                            return latest
                        s.membership_dirty = False
                    latest = self.ctx.store.playlists.mirror_state(s.local_id) or latest
                mirror = latest
            return mirror
        finally:
            with self.lock:
                s.membership_publishing = False

    def _sync_recording_queue(self, s):
        """Refresh Music's loaded tail from the ordinary playlist, without Play."""
        if s is not self.session or s.stop.is_set():
            return
        mirror = self.ctx.store.playlists.mirror_state(s.local_id)
        if not mirror:
            return
        # Send desired state, one way. The extension adds missing songs and
        # refreshes Music itself; the app never reads YouTube's playlist back
        # or waits for it to match the saved queue.
        try:
            mirror = self._send_recording_membership(s, mirror)
        except WorkClosing:
            raise
        except Exception:
            if not mirror['provider_playlist_id']:
                attempts = getattr(s, 'publish_retries', 0) + 1
                s.publish_retries = attempts
                if attempts <= 3:
                    logger.warning('Radio provider playlist creation deferred (attempt %d)',
                                   attempts, exc_info=True)
                    return Again(0 if attempts == 1 else .5 * 2 ** (attempts - 2))
            raise
        if mirror is None:
            return
        s.publish_retries = 0
        self._send_recording_queue(s, mirror)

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
        with self.lock:
            s = self.session
            if s is None or s.episode_id != episode_id or not self._is_current(s):
                return {'ok': False}
        # Read membership without the state lock. A checkpoint finalizer owns
        # the database before acquiring that lock; reversing the order here
        # would deadlock direct callers against a completed stream publication.
        playlist = self.ctx.store.playlists.device_playlist(s.local_id)
        rows = playlist['entries'] if playlist else ()
        index = next((i for i, row in enumerate(rows) if row['id'] == occurrence_id), None)
        group = self.ctx.store.radio_catalog.recording_group(rows[index]['recording_id']) if index is not None else None
        with self.lock:
            if (s is not self.session or not self._is_current(s) or index is None
                    or index >= len(s.tracks)
                    or s.tracks[index].get('recording_id') != rows[index]['recording_id']):
                return {'ok': False}
            if observed_at is not None and getattr(s, 'last_rotation_at', 0.0) > 0 and observed_at <= s.last_rotation_at:
                return {'ok': True, 'changed': False}
            if index == s.position or (forward_only and index <= s.position):
                return {'ok': True, 'changed': False}
            if ending:
                radio_journal.finish(s.journal, at=self.ctx.now_fn(), **ending)
            self.recordings.rotate(s, occurrence_id, index=index)
            track = s.tracks[index]
            radio_journal.slot(s.journal, track, occurrence_id, s.starts[track['key']], group=group)
            s.last_rotation_at = time.monotonic()
        # Scheduling is fast. Saved-playlist appends and stream calculations
        # run on coordinator readers with short writer finalizers. The active
        # stream retains its identity; existing policy handles staggered expiry.
        self._schedule_recording_directions(s)
        self.work.submit(self._save_recording_progress, s).add_done_callback(
            self._recording_progress_finished)
        self._notify_ui(playback=True)
        return {'ok': True, 'changed': True}

    @staticmethod
    def _recording_progress_finished(pending):
        try:
            pending.result()
        except Exception:
            logger.warning('Radio playback progress deferred', exc_info=True)

    def _save_recording_progress(self, s):
        with self.lock:
            if s is not self.session or not self._is_current(s):
                return
        self._persist(s)
        self._wake(s)

    def _end_occurrence(self, s, index, occurrence_id, unplayed, ending):
        track = s.tracks[index]
        now = self.ctx.now_fn()
        if unplayed and not track.get('unplayed') and not any(t['key'] == track['key'] for t in s.heard):
            track['unplayed'] = True
            s.journal.append(dict(kind='failure', at=now, recording=track['recording_id'],
                                  occurrence=occurrence_id, exit='failed'))
            return True
        if ending:
            radio_journal.finish(s.journal, occurrence_id, now, **ending)
        return False

    def _prepared_recording_transition(self, episode_id, occurrence_id, *, unplayed, unplayed_reason, ending):
        with self.lock:
            s = self.session
            if s is None:
                return None  # Rejoining the saved session belongs to the worker.
            if s.episode_id != episode_id or not self._is_current(s):
                return {'ok': False, 'entries': []}
            if unplayed and unplayed_reason not in {
                    'media_decode', 'media_unsupported', 'youtube_unplayable',
                    'Radio occurrence has no playable source'}:
                logger.info('Radio continuation rejected: unsupported unplayed reason '
                            'episode=%s occurrence=%s reason=%r', episode_id, occurrence_id, unplayed_reason)
                return {'ok': False, 'entries': []}
            local_id = s.local_id
        # Read membership without the state lock. A checkpoint finalizer owns
        # the database before acquiring that lock; reversing the order here
        # deadlocks direct callers against a completed stream publication.
        playlist = self.ctx.store.playlists.device_playlist(local_id)
        rows = playlist['entries'] if playlist else []
        index = next((i for i, row in enumerate(rows) if row['id'] == occurrence_id), None)
        if index is None or index + 1 >= len(rows):
            return None
        entries = self.recordings.entries(s, position=index + 1, count=1)
        schedule_unplayed = False
        with self.lock:
            if s is not self.session or not self._is_current(s):
                return {'ok': False, 'entries': []}
            if [track['key'] for track in s.tracks] != [row['identity_key'] for row in rows]:
                return None
            if unplayed:
                if (index >= len(s.tracks)
                        or s.tracks[index].get('recording_id') != rows[index]['recording_id']):
                    return None
            schedule_unplayed = self._end_occurrence(s, index, occurrence_id, unplayed, ending)
        if schedule_unplayed:
            self._schedule_recording_directions(s)
            self.work.submit(self._save_recording_progress, s).add_done_callback(
                self._recording_progress_finished)
            self._notify_ui()
        return {'ok': True, 'entries': entries}

    def recording_transition(self, episode_id, occurrence_id, *, advance, unplayed=False,
                             unplayed_reason=None, ending=None):
        """Serve the saved successor for an app-owned source transition.

        This read does not rotate the slot or infer a listen. Only concrete
        media failures may mark an unavailable occurrence; elapsed startup time
        and missing provider reports are not source failures.
        """
        if not advance:
            raise ValueError('Queue rotation belongs to rotate_recording')
        # Serve an already-committed successor without waiting behind the
        # planner's operation lock or a coordinator turn.
        prepared = self._prepared_recording_transition(
            episode_id, occurrence_id, unplayed=unplayed, unplayed_reason=unplayed_reason, ending=ending)
        if prepared is not None:
            return prepared
        if self.session is None:
            self.join()
        if unplayed and unplayed_reason not in {
                'media_decode', 'media_unsupported', 'youtube_unplayable',
                'Radio occurrence has no playable source'}:
            logger.info('Radio continuation rejected: unsupported unplayed reason '
                        'episode=%s occurrence=%s reason=%r', episode_id, occurrence_id, unplayed_reason)
            return {'ok': False, 'entries': []}
        # Read playlist membership and catalog details outside self.operation so
        # direct callers never invert lock order against @finalizer methods that
        # hold the database writer lock before acquiring self.operation.
        for _ in range(3):
            with self.lock:
                s = self.session
                if not s or s.episode_id != episode_id or not self._is_current(s):
                    return {'ok': False, 'entries': []}
                local_id = s.local_id
                current_keys = [track['key'] for track in s.tracks]
            playlist = self.ctx.store.playlists.device_playlist(local_id)
            if playlist is None:
                return {'ok': False, 'entries': []}
            rows = playlist['entries']
            index = next((i for i, row in enumerate(rows) if row['id'] == occurrence_id), None)
            if index is None:
                logger.debug('Radio occurrence no longer available: occurrence=%s', occurrence_id)
                return {'ok': False, 'entries': []}
            row_keys = [row['identity_key'] for row in rows]
            details = (self.ctx.store.radio_catalog.recording_details(row_keys)
                       if row_keys != current_keys else None)
            entries = (self.recordings.entries(s, position=index + 1, count=1, playlist=playlist)
                       if index + 1 < len(rows) else None)
            retry = False
            pending = False
            marked_unplayed = False
            retained = None
            with self.operation, self.lock:
                if s is not self.session or s.episode_id != episode_id or not self._is_current(s):
                    return {'ok': False, 'entries': []}
                if [track['key'] for track in s.tracks] != row_keys:
                    if details is None:
                        retry = True
                    else:
                        self.recordings.apply_reconciled(s, playlist, details, retain=False)
                        retained = (s.candidates, list(s.tracks))
                if not retry:
                    if index >= len(s.tracks):
                        logger.debug('Radio occurrence no longer available: occurrence=%s', occurrence_id)
                        return {'ok': False, 'entries': []}
                    marked_unplayed = self._end_occurrence(s, index, occurrence_id, unplayed, ending)
                    if index + 1 < len(s.tracks):
                        if entries is None:
                            retry = True
                    else:
                        pending = True
            if retained is not None:
                # Candidate hydration can read musical profiles from SQLite; run
                # it outside self.operation and self.lock to preserve lock order.
                retained[0].retain(retained[1])
            if retry:
                continue
            if pending:
                self._schedule_recording_directions(s)
                return {'ok': False, 'entries': []}
            if marked_unplayed:
                self._schedule_recording_directions(s)
                self.work.submit(self._save_recording_progress, s).add_done_callback(
                    self._recording_progress_finished)
                self._notify_ui()
            return {'ok': True, 'entries': entries}
        return {'ok': False, 'entries': []}

    def recording_resume(self, playlist_id, episode_id, position):
        if self.session is None:
            self.join()
        with self.lock:
            s = self.session
            if (not s or not self._is_current(s) or s.episode_id != episode_id
                    or s.local_id != playlist_id or not 0 <= position <= s.furthest):
                return {'ok': False}
        # Resolve playlist entries outside self.operation to preserve lock order
        # against @finalizer methods (store._lock -> self.operation).
        try:
            entries = self.recordings.entries(s, position=position)
        except ValueError:
            logger.debug('Radio playlist no longer available during resume', exc_info=True)
            return {'ok': False}
        status = self.status()
        with self.lock:
            if (s is not self.session or not self._is_current(s)
                    or s.episode_id != episode_id or s.local_id != playlist_id
                    or not 0 <= position <= s.furthest):
                return {'ok': False}
            s.last_rotation_at = time.monotonic()
            s.journal.append(dict(kind='replay', at=self.ctx.now_fn(),
                                  recording=s.tracks[position]['recording_id']))
        return {'ok': True, **status, 'entries': entries}

    def replay_start(self, launch):
        """Read the original result without reserving playback command order."""
        try:
            with cancellable_work(launch.cancelled.is_set):
                while not launch.finished.wait(.05):
                    check_stopping()
        except WorkClosing:
            return {'ok': False, 'reason': 'Stopped during start.', **self.status()}
        result = self.launch_result(launch.launch_id)
        result.pop('pending', None)
        return {**result, 'joined': bool(result.get('ok'))}

    def _reserve_launch(self, launch, session):
        with cancellable_work(launch.cancelled.is_set):
            reserved = self.persistence.reserve_launch(launch.launch_id, session.episode_id)
            if reserved and launch.launch_id is not None:
                with self.lock:
                    self.launch_receipts[launch.launch_id] = session.episode_id
                    self.launch_receipts.move_to_end(launch.launch_id)
                    while len(self.launch_receipts) > 128:
                        self.launch_receipts.popitem(last=False)
        return reserved
