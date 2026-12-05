"""Saved-playlist radio, observed through the extension's native playback state.

Start the selected song in a new YouTube playlist, then fill its queue after
playback begins. Ask Music's native refresh handler to fetch the saved
playlist, without supplying playback items or reloading the tab.
"""
import json
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime
from uuid import uuid4
from weakref import ref
from types import SimpleNamespace

from starlette.websockets import WebSocketDisconnect

from yt_playlist.core.activity import (activity_for, cancellable_work, check_stopping, WorkBudgetExceeded, WorkClosing)
from yt_playlist.core.accounts import client_for
from yt_playlist.core.bridge import BridgeError
from yt_playlist.core.db_context import RequestRead
from yt_playlist.core.domain_lock import DomainLock
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_policy import RadioPolicy
from yt_playlist.rec import choice_evidence, measurement, radio_tuning
from yt_playlist.web.radio_edits import AppendOperation, SongContinuation
from yt_playlist.web.radio_launch import INITIAL_TRACKS, RadioLaunch, SeededCreateUncertain
from yt_playlist.web.radio_listening import RadioListening
from yt_playlist.web.radio_mutations import MutationResult, PlaylistTarget, RadioMutations
from yt_playlist.web.radio_playlist_tail import LOOKAHEAD, RadioPlaylistTail
from yt_playlist.web.radio_playlist_io import PlaylistChanged, PlaylistPending, RadioPlaylistIO
from yt_playlist.web.radio_playback import RadioPlayback, PlaybackRequest, PlaybackUnavailable
from yt_playlist.web.radio_persistence import RadioPersistence, encode, restore
from yt_playlist.web.radio_recording_playback import RecordingRadioPlayback
from yt_playlist.rec.radio_restored import RestoredCandidates
from yt_playlist.library.music_api_composition import music_api
from yt_playlist.library.live_plays import resolve_identity
from yt_playlist.web.radio_preparation import RadioPreparation
from yt_playlist.web.radio_projection import saved_view, status_view
from yt_playlist.web.radio_state import LaunchAdmission, Phase, PlaybackRecovery
from yt_playlist.core.worker_coordinator import Again, checkpoint
from yt_playlist.core.read_role import background_reads, is_background_read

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
        self.tuning_owner = None
        self.tuning_pending = None
        self.tuning_unconfirmed = None
        self.session = None
        self.offer = None
        self.offer_id = None
        used_seed_menu = ctx.store.settings.get_setting(USED_SEED_MENU)
        self.used_seed_menu = used_seed_menu if isinstance(used_seed_menu, str) and used_seed_menu else None
        paused = lambda: getattr(ctx.store, 'activity_paused', False)
        self.persistence = RadioPersistence(ctx.store.radio_checkpoints, paused=paused, snapshot=self._checkpoint)
        self.playback = RadioPlayback(ctx.bridge)
        self.playlists = RadioPlaylistIO(ctx.store.playlists, paused=paused)
        self.mutations = RadioMutations(self.playlists, self.persistence, ctx.store.tracks,
                                       lambda: self.ctx.now_fn(), paused=paused,
                                       rotation_facts=lambda keys: ctx.store.radio_catalog.rotation_facts(keys))
        self.policy = RadioPolicy(ctx.store, lambda: self.ctx.now_fn())
        self.listening = RadioListening(ctx.store, self.playback, self.policy, self.lock, lambda: self.ctx.now_fn())
        self.recordings = RecordingRadioPlayback(ctx.store, lambda: music_api(ctx), self.policy,
                                                 lambda: ctx.now_fn(), self._schedule_recording_directions,
                                                 self._dispatch_recording_boundary, operation=self.operation)
        self.launch = RadioLaunch(ctx.store, self.playlists, self.persistence, self.policy,
                                  self.lock, lambda: self.ctx.now_fn())
        self.preparation = RadioPreparation(ctx.store, self.policy, self.work, lambda: self.ctx.now_fn())
        self.preparing = False
        self.checked_playlist = None
        self.launch_requests = {}
        self.launch_receipts = self.persistence.launch_receipts()
        self.seeded_recovery = ctx.store.radio_checkpoints.pending_seeded_launch()
        self.cancelled_launches = OrderedDict()
        self._background_steps = {}

    def _schedule_steps(self, name, steps):
        self._background_steps[name] = steps
        self.work.schedule(name, lambda: self._advance_steps(name))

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
            self.work.schedule(name, lambda: self._advance_steps(name))

    def stop_workers(self):
        for name in tuple(self._background_steps):
            self.work.coordinator.cancel(name)
        # A reader may currently be executing next(steps). Drop scheduled
        # ownership; its cancellation boundary unwinds the generator. Closing
        # it here would race that reader ("generator already executing").
        self._background_steps.clear()

    def _playing(self):
        """The extension's fresh playback presence is authoritative, not saved state."""
        return self.playback.current()

    def _is_current(self, s):
        if s and s.app_owned:
            return not s.stop.is_set() and not s.stopped_by_user
        return self.listening.current(s)

    def prepare(self):
        """Schedule preparation without waiting on session work or browser replies."""
        if self.ctx.store.activity_paused:
            return
        # Playback heartbeats call this from the WebSocket response pump. A busy
        # session can retry on the next heartbeat; it must not hold up its own replies.
        if not self.lock.acquire(blocking=False):
            return
        try:
            if self.session and self.session.app_owned and (
                    self.session.monitoring or self.session.stopped_by_user):
                return
            playing = self._playing().get("playlist_ytm_id")
            if self.session and self.session.seeded_launch and playing == self.session.playlist:
                self._wake(self.session)
            settled = (self.session and (self.session.monitoring or self.session.stopped_by_user
                        or not self._is_current(self.session))) or (
                        self.session is None and playing == self.checked_playlist)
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
                    self.checked_playlist = playing
                    if self.offer is None and self.session is None:
                        with cancellable_work(lambda: serial != self.tuning_serial or self.seed_requests > 0):
                            self.seeds()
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
            state = self.launch.checkpoint_view(self._playing(), reader=reader)
        with self.lock:
            if self.used_seed_menu is not None:
                state['used_seed_menu'] = self.used_seed_menu
        return state

    def bootstrap(self, *, reader=None):
        """Return the panel's session and currently eligible seed suggestions."""
        state = self.state(reader=reader)
        if state.get('active'):
            return {"state": state, "seeds": [], "seedMenu": None,
                    "playback": {"connected": self.ctx.bridge.connected, "now_playing": self._playing() or None}}
        store = self.ctx.store if reader is None else reader
        menu_id, tracks = self._seed_offer(store)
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
        """Keep a resumable pointer using the existing settings API."""
        self.persistence.save(s, store=self.ctx.store, now=self.ctx.now_fn())

    def _checkpoint(self, s):
        """Capture current state under save ownership; never wait for I/O here."""
        with self.lock:
            if s is not self.session or not (s.playlist or s.app_owned and s.local_id):
                return
            s.settle()
            return encode(s)

    def join(self, *, cancelled=None):
        """Resume only owned playback; never navigate from a restored checkpoint."""
        with self.lock:
            s = self.session
            if s and (s.monitoring or s.stopped_by_user or not s.app_owned and not self.ctx.bridge.connected):
                return self.status()
            serial = self.tuning_serial
        if s is None:
            # Build a detached session. Adoption can await YouTube; it must not
            # reserve the live session or operation lock against an urgent Start,
            # Stop or Tune. Publish only into the destination we inspected.
            adopted = False
            state = None
            try:
                playing, clients = self._playing(), self.ctx.client_provider() or {}
                state = self.persistence.load()
                if state and state.get('app_owned'):
                    candidates = RestoredCandidates(self.ctx.store, self.ctx.now_fn, state, RadioCandidates)
                    s = restore(state, None, None, candidates)
                    self.recordings.reconcile(s)
                elif state and state.get('stopped') and state.get('playlist') == playing.get('playlist_ytm_id'):
                    return self.status()
                else:
                    s = self.launch.resume(state, playing, clients, RadioCandidates)
            except (ValueError, KeyError, TypeError):
                logger.warning('Could not restore the saved Radio Session', exc_info=True)
            if s is None:
                s = self.launch.adopt(playing, clients, RadioCandidates)
                adopted = s is not None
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
            if s and adopted:
                self._mirror(s, s.tracks)
                self.listening.update(s)
                self._persist(s)
            elif s and s.stopped_by_user and s.phase != (state or {}).get('phase'):
                self._persist(s)
        with self.lock:
            s = self.session
            if (s and not s.stopped_by_user and not s.monitoring and not (s.seeded_launch and s.halted)
                    and self._is_current(s) and (s.app_owned or self.ctx.bridge.connected) and self.work.accepting):
                s.stop = threading.Event()
                if s.playback_intent is None:
                    s.playback_intent = self.ctx.bridge.current_playback_intent()
                self._start_monitor(s)
        return self.status()

    def _start_monitor(self, s):
        s.monitoring = True
        try:
            monitor = self._monitor_recordings if s.app_owned else self._monitor
            self._schedule_steps(f'radio-session-{id(s)}', monitor(s))
        except Exception:
            s.monitoring = False
            raise

    def _monitor_recordings(self, s):
        """Maintain previews while player observations drive playback progress.

        Restoring a session must rejoin this work without navigating or replaying
        a launch. Ask Music to refresh the saved tail while retaining its audio.
        Song observations plan once per transition; this loop also
        completes deferred stream fills.
        Catalog work never holds the foreground playback operation lock.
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
                        needs_seed_plan = (s.position >= 0 and not s.directions_initial_requested and s.directions is not None
                                           and not any(s.directions.slots))
                    if needs_seed_plan:
                        # Recover an acknowledged seed after restart. An
                        # unplayed seed must reach audio before catalog work.
                        self._schedule_recording_directions(s)
                    with self.work.worker_run('radio_session'), cancellable_work(cancelled):
                        self._sync_recording_queue(s)
                        if s.position >= 0:
                            self._refresh_now(s)
                        self.listening.fill_tuned_streams(s, cancelled=cancelled)
                        self._persist(s)
                except WorkClosing:
                    if cancelled():
                        break
                except Exception:
                    logger.warning('Radio recording maintenance deferred', exc_info=True)
        finally:
            with self.lock:
                s.monitoring = False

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
                        # This is a completed foreground result, not a reader
                        # calculation. Queue its small write on the sole writer.
                        self.work.submit(self.ctx.store.settings.set_setting, 'radio_seed_offer', saved)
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
            if s is not None and s.app_owned and s.local_id and self._is_current(s):
                local_id = s.local_id
            else:
                local_id = None
            if (s is not None and s.playlist and not s.stop.is_set() and not s.halted
                    and self.ctx.bridge.connected
                    and self.ctx.bridge.playback_intent_current(s.playback_intent)
                    and (s.starting or time.monotonic() < s.launch_deadline
                         or self.listening.player(s, allow_paused=True))):
                return s.playlist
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
            pending = self.tuning_pending
            if pending and pending[0] == self.tuning_serial and not state['stopped']:
                state['tuning_pending'] = dict(pending[1])
            state['tuning_confirmed'] = self.tuning_unconfirmed is not s or s is None
            return state

    def learn_duration(self, video_id, duration):
        """Refresh exact-video display metadata without changing playback or its queue."""
        with self.lock:
            s = self.session
            if s is None:
                return
            tracks = [{**t, 'duration': duration} if t.get('video_id') == video_id else t for t in s.tracks]
            s.accept_tracks(tracks, self.ctx.now_fn())

    def history_tracks(self, state, *, reader=None):
        """Render live metadata even when repair deliberately discarded catalog writes."""
        history = state.get('history', [])
        store = self.ctx.store if reader is None else reader
        stored = store.radio_catalog.recording_details([t['key'] for t in history])
        durations = store.tracks.durations_for_videos(list({t['video_id'] for t in history if t.get('video_id')}))
        return [{**t, **stored.get(t['key'], {}),
                 'duration': durations[t['video_id']] if t.get('video_id') in durations
                 else stored.get(t['key'], {}).get('duration', t.get('duration'))} for t in history]

    def stop(self, *, launch_id=None, episode_id=None):
        if episode_id is not None:
            with self.lock:
                # Replacing this episode's audio must not cancel a newer Start.
                s = self.session
                if s is None or s.episode_id != episode_id or s.phase == Phase.STOPPED:
                    return {"ok": True, **self.status()}
                s.request_stop(reason='playback_handoff')
                if not s.monitoring:
                    s.move(Phase.STOPPED)
            self.work.submit(self._persist, s)
            return {"ok": True, **self.status()}
        with self.lock:
            recovery = self.seeded_recovery
            if recovery and launch_id is not None and recovery['launch_id'] != launch_id:
                recovery = None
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
                    request.set()
            if launch_id is None:
                self.tuning_serial = self.reserve_action()
            if recovery:
                self.seeded_recovery = None
        if recovery:
            self.work.submit(self._take_seeded_recovery, recovery['launch_id'])
        with self.lock:
            s = self.session
            if s and (launch_id is None or s.launch_id == launch_id):
                if s.phase == Phase.STOPPED:
                    return {"ok": True, **self.status()}
                s.request_stop(reason='cancel_launch' if launch_id else 'stop_request')
                if not s.monitoring:
                    s.move(Phase.STOPPED)
            else:
                s = None
        if s:
            # Stop is live cancellation; only its checkpoint needs the writer.
            # Never restore a session or borrow the writer in this request.
            self.work.submit(self._persist, s)
        else:
            with self.ctx.store.read_view() as reader:
                saved = self.persistence.view(reader)
            if saved and (launch_id is None or saved.get('launch_id') == launch_id):
                # Identify the saved episode now. A newer Start can publish
                # before this command runs and must not inherit the old Stop.
                self.work.submit(self.persistence.stop_saved, launch_id,
                                 episode_id=saved['episode_id'])
        return {"ok": True, **self.status()}

    def suspend(self):
        """A disconnected extension can reattach; it is not an explicit Stop."""
        with self.lock:
            s = self.session
            if s is None:
                return
            if s.app_owned:
                # Extension connectivity does not own the ordinary player.
                return
            recovery = self.seeded_recovery
            if (recovery and recovery['episode_id'] == s.episode_id
                    and not s.monitoring and s.stop in self.launch_requests):
                # Let the in-flight Start record a proven rejection. Stop still
                # cancels its admission and removes its recovery record.
                return
            s.stop.set()
            self._wake(s)

    def resume_playback(self, playlist, video, episode, *, intent):
        """An explicit Play may reclaim the saved session; reconnect alone never navigates."""
        with self.persistence.lock:
            state = self.state()
            with self.lock:
                if self.session is not None:
                    state = self.status()
                target = state.get('resume_player')
                if (not self.ctx.bridge.connected or not target or
                        (target['playlist_ytm_id'], target['video_id'], target['radio_session_id'])
                        != (playlist, video, episode)):
                    return {'ok': False}
                try:
                    sent = self.playback.navigate(playlist, video, intent=intent)
                    if sent and self.session and self.session.episode_id == episode:
                        self.session.playback_intent = intent
                        self.session.playback_recovery = None
                except BridgeError:
                    logger.debug('Radio resume deferred', exc_info=True)
                    return {'ok': False}
        # Scheduling a navigation is not confirmation that playback has started.
        return {'ok': bool(sent)}

    @staticmethod
    def _target(s):
        return PlaylistTarget(s.client, s.playlist, s.local_id, s.title, s.episode_id, s.stop, s.identity)

    def _apply_mutation_result(self, s, result: MutationResult):
        with self.lock:
            s.accept_mutation(result, self.ctx.now_fn())

    def _mirror(self, s, tracks):
        """Atomically publish confirmed contents, retaining an unchanged prefix."""
        self.playlists.publish(s.local_id, s.title, s.tracks, tracks, self.ctx.now_fn())

    def _remote_tracks(self, s, *, expected=None):
        return self.playlists.read(s.client, s.playlist, expected=expected)

    def seen(self, menu_id):
        if self.session is None:
            self.join()
        with self.operation:
            result, keys = self.listening.seen(self.session, menu_id)
            worker = getattr(self.ctx, "enrich_worker", None)
            if worker and keys:
                worker.prioritize(list(keys))
            return result

    def _refresh_candidates(self, s):
        """Publish a prepared upgrade only into the still-current session."""
        if s is not self.session:
            return
        upgrade = self.preparation.upgrade(s, RadioCandidates, getattr(self.ctx, 'rec_worker', None))
        if upgrade is None:
            return
        with self.lock:
            if s is not self.session or s.stop.is_set():
                return
            s.candidates, s.directions = upgrade.candidates, upgrade.directions
            s.exhausted = False
            s.feedback_dirty = False
        self._persist(s)
        logger.info("Radio upgraded fallback candidates: regions=%d", len(upgrade.candidates.modes))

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
                    with self.operation, self.lock:
                        if s is self.session and s.candidates is candidates and not s.stop.is_set():
                            snapshot.publish(lambda: candidates.apply_now(sample))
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

    def _reject_tail(self, s, tail, track):
        self.listening.reject(s, track)
        tail.clear_wait()
        tail.proposed = self.policy.replenish(s.candidate_view(), s.history_view(), tail.proposed, tail.slot,
                                             excluded=tail.excluded)
        self._persist(s)

    def _apply_tail(self, s, tail):
        """Coordinate policy/playback between confirmed transactions, bounded for Stop."""
        tail.saved = False
        result = None
        for _ in range(7):
            if s.stop.is_set():
                return False
            if result is None:
                result = self.mutations.read_tail(self._target(s), tail, s.playlist_view(self.ctx.now_fn()))
                self._apply_mutation_result(s, result)
                self._persist(s)
            if result.rejected:
                self._reject_tail(s, tail, result.rejected)
                result = None
                continue
            if result.tracks is None:
                return False
            remote = list(result.remote)
            ids = tuple(row['videoId'] for row in remote)
            player = self.listening.player(s)
            playing = self.playback.current()
            # The monitor already observed playback before entering this edit.
            # While confirming an explicit addition, reuse that fresh sample
            # only if the independent heartbeat still agrees. Cleanup, song
            # changes and stale samples always get a new browser observation.
            confirmed_player = (tail.play and not tail.play.get('sent') and not s.requested_direction
                                and player and playing.get('playlist_ytm_id') == s.playlist
                                and playing.get('video_id') == player.get('video_id'))
            if not confirmed_player:
                self.listening.observe(s)
                player = self.listening.player(s)
            position = self.listening.position(s, player.get('video_id')) if player else None
            if position is not None and not player.get('paused'):
                self.listening.record_player(s, position, player)
            # An acknowledged write can have raced a song change. Replan the
            # unsent future only after pending readback has settled that write.
            view, history = s.candidate_view(), s.history_view()
            prefix = self.policy.selection_prefix(tail.proposed, tail.resequence_after, history)
            mismatch = any(self.policy.genre_mismatch(view, history, t) for t in prefix)
            if tail.resequence_after is not None or mismatch:
                if mismatch:
                    prefix = [t for t in prefix if not self.policy.invalid(view, history, t)]
                    tail.choice_id = None
                tail.proposed = self.policy.replenish(view, history, prefix, tail.slot, excluded=tail.excluded)
                tail.resequence_after = None
                self._persist(s)
            if tail.waiting is None and (tail.slot != view.directions.active or tail.play):
                heard = {track['video_id'] for track in history.heard}
                upcoming = [track for track in tail.proposed if track['video_id'] not in heard]
                spaced = self.policy.selection_spacing_prefix(view, history, upcoming, play=tail.play)
                if len(spaced) < len(upcoming):
                    repaired = self.policy.replenish(view, history, spaced, tail.slot, excluded=tail.excluded)
                    repaired_spacing = self.policy.selection_spacing_prefix(view, history, repaired, play=tail.play)
                    if len(repaired_spacing) > len(spaced):
                        if repaired[0]['video_id'] != upcoming[0]['video_id']:
                            s.choices.pop(upcoming[0]['video_id'], None)
                            tail.choice_id = None
                        tail.proposed = repaired
                        self._persist(s)
            decision = tail.plan(remote, s.playlist_view(self.ctx.now_fn()), self.listening.queue_player(s, player))
            # The target is playable as soon as its addition is confirmed. Remove
            # the old future while Music loads it, rather than delaying playback
            # for that independent write and its readback.
            if tail.play and not tail.play.get('sent') and tail.play['video_id'] in ids:
                self._persist(s)
                if self._handoff_song(s, tail):
                    # Selection can advance immediately. Recheck the observed
                    # song before sending the already-planned cleanup edit.
                    continue
            if decision.complete:
                return True
            edit = decision.edit
            if edit is None or s.stop.is_set():
                return False
            if position is None and edit.kind != 'add':
                # The removed song can still finish in native playback. Preserve
                # the confirmed successor until a real saved slot is playing.
                s.refresh_needed = True
                self.listening.observe(s, refresh_confirmed=True)
                return False
            result = self.mutations.edit_tail(self._target(s), s.edits, s.playlist_view(self.ctx.now_fn()), edit, tuple(remote))
            self._apply_mutation_result(s, result)
            self._persist(s)
            if result.status in {'rejected', 'discarded'}:
                if result.rejected:
                    self._reject_tail(s, tail, result.rejected)
                    result = None
                    continue
                return False
            if result.tracks is None:
                return False
            s.refresh_needed = True
            self._persist(s)
            # edit_tail already returned a complete, confirmed readback. Plan
            # from that snapshot instead of fetching the same playlist again.
        return False

    def _handoff_song(self, s, replacement):
        with self.lock:
            play = replacement.play
            if (not play or play.get('sent') or s.requested_direction or s.stop.is_set()
                    or s is not self.session or not self._is_current(s)):
                return
            video = play['video_id']
            player = self.listening.player(s, allow_paused=True)
            if (not player or not player.get('video_id') or replacement.play_prefix is None
                    or video in s.directions.blocked
                    or video not in {t['video_id'] for t in replacement.proposed}
                    or video not in {t['video_id'] for t in s.tracks}):
                return
            # An uncertain delivery is never repeated. This live flag, like the
            # playback intent itself, is deliberately absent from checkpoints.
            play['sent'] = True
            if player.get('video_id') == video and not player.get('paused'):
                if self.ctx.bridge.playback_intent_current(play['intent']):
                    s.playback_intent = play['intent']
                return
            prior = player['video_id']
            if (position := self.listening.position(s, prior)) is not None:
                prior = s.tracks[position]['video_id']
            handoff = SongContinuation(video, replacement.choice_id, tuple(replacement.excluded), prior)
            try:
                sent = self.playback.navigate(s.playlist, video, intent=play['intent'], continuation=True)
                if sent:
                    s.playback_intent = play['intent']
                    s.playback_recovery = None
                    s.edits.handoff = handoff
                    logger.info("Radio song handoff: playlist=%s video=%s elapsed=%.3fs",
                                s.playlist, video,
                                time.monotonic() - play.get('requested_at', time.monotonic()))
                return sent
            except BridgeError:
                s.edits.handoff = handoff
                logger.warning("Radio playback handoff unconfirmed: playlist=%s video=%s",
                               s.playlist, video, exc_info=True)
                s.selection_error = 'Playback not confirmed. Check the current song before choosing again.'

    def _finish_replacement(self, s):
        replacement = s.replacement
        if not self._apply_tail(s, replacement):
            return False
        with self.lock:
            # Finish an in-flight saved edit before applying the latest choice,
            # without waiting for playback to adopt a superseded direction.
            if s.requested_direction:
                s.edits.finish(replacement)
                return True
        replacement.saved = True
        s.refresh_needed = True
        if not replacement.play:
            self.listening.observe(s)
            if not s.browser.get("playback_synced"):
                return False
        with self.lock:
            # A newer request may arrive while the browser acknowledgement waits.
            if s.requested_direction:
                s.edits.finish(replacement)
                return True
            if s.stop.is_set() or not self._is_current(s):
                return False
        if not self._replan_selection(s, replacement=replacement):
            return False
        self.listening.update(s)
        return True

    def _replan_selection(self, s, *, request=None, replacement=None):
        """Plan a queued or confirmed selection without owning the session lock."""
        with self.lock:
            if (s is not self.session or s.stop.is_set() or not self._is_current(s)
                    or s.requested_direction is not request or s.replacement is not replacement):
                return False
            view, history = s.candidate_view(), s.history_view()
            source, dirty = s.directions, s.feedback_dirty
            before = source.snapshot()
            metadata_revision = s.metadata_revision
            if request is not None:
                selection = deepcopy(request)
            else:
                selection = {'tracks': deepcopy(replacement.proposed), 'slot': replacement.slot,
                             'excluded': list(replacement.excluded), 'play': deepcopy(replacement.play)}
        # Both genre validation and continuation can read the catalog or load
        # the restored candidate model. Work only against the detached menu.
        planning = replace(view, directions=before)
        resequence_after = selection.get('resequence_after')
        tracks = self.policy.selection_prefix(selection['tracks'], resequence_after, history)
        mismatch = request is not None and any(
            self.policy.genre_mismatch(planning, history, track) for track in tracks)
        spaced = (self.policy.selection_spacing_prefix(planning, history, tracks, play=selection.get('play'))
                  if request is not None and selection.get('choice') else tracks)
        prior_head = tracks[0]['video_id'] if tracks else None
        if (resequence_after is not None or mismatch or len(spaced) < len(tracks)
                or (selection.get('play') and replacement is not None)):
            tracks = self.policy.replenish(planning, history, spaced, selection['slot'],
                                           excluded=selection.get('excluded', ()))
        with self.lock:
            if (s is not self.session or s.stop.is_set() or not self._is_current(s)
                    or s.candidate_view() != view or s.history_view() != history
                    or s.requested_direction is not request or s.replacement is not replacement
                    or s.feedback_dirty != dirty or s.metadata_revision != metadata_revision
                    or vars(source) != vars(before)):
                return False
            if request is not None:
                changed_head = prior_head is not None and (not tracks or tracks[0]['video_id'] != prior_head)
                choice = None if mismatch or changed_head else selection['choice']
                if resequence_after is not None and (not tracks or tracks[0]['video_id'] != resequence_after):
                    choice = None
                s.edits.begin(RadioPlaylistTail(s.tracks, tracks, selection['slot'], choice_id=choice,
                    play=selection.get('play'), excluded=selection.get('excluded', ())))
                s.choices.clear()
                if choice and tracks:
                    s.choices[tracks[0]['video_id']] = choice
                s.edits.requested = None
            else:
                branch = source.slots[replacement.slot]
                branch['tracks'] = tracks
                source.active = replacement.slot
                # The published continuation may still be filling after the saved edit settles.
                source.continuation_excluded = set(replacement.excluded)
                source.revision += 1
                if not source.filling:
                    source.menu_id = uuid4().hex
                s.edits.finish(replacement)
                s.exhausted = False
                s.error = None
                saved = {track['video_id'] for track in s.tracks}
                s.choices = {video: choice for video, choice in s.choices.items() if video in saved}
                if replacement.play and replacement.play['video_id'] not in saved:
                    s.selection_error = 'That song could not be added. Choose another song from the stream.'
        self._persist(s)
        return True

    def reserve_action(self):
        """Order user requests independently of work holding the session lock."""
        with self._action_lock:
            self._action_serial += 1
            return self._action_serial

    def select(self, proposal_id, menu_id, video_id=None, *, recording_key=None, serial=None, intent=None):
        # The observer owns provider writes and finishes any in-flight append.
        # App-owned selection dispatches the pending queue edit, then saves it
        # through the frontend writer. No extension receipt can delay or veto
        # that choice. Observations reconcile whatever actually starts playing.
        serial = self.reserve_action() if serial is None else serial
        requested_at = time.monotonic()
        if self.session is None:
            self.join()
        if self.session and self.session.app_owned:
            with self.operation:
                s = self.session
                if serial <= self.tuning_serial or not self._is_current(s):
                    return {'ok': False, **self.status()}
                self.listening.capture_menu(s)
                key = recording_key
                if key is None and video_id:
                    row = self.ctx.store.radio_catalog.details([video_id]).get(video_id)
                    key = row['key'] if row else None
                result = self.recordings.select(s, proposal_id, menu_id, key)
                if result['ok']:
                    self.tuning_serial = serial
                    self._persist(s)
                    self._wake(s)
                return {**self.status(), **result}
        with self.lock:
            if serial <= self.tuning_serial:
                logger.info("Radio selection superseded: serial=%d latest=%d", serial, self.tuning_serial)
                return {"ok": False, "reason": "Selection superseded."}
            s = self.session
            result, changed = self.listening.select(s, proposal_id, menu_id, video_id, intent=intent)
            if changed:
                # A newer explicit choice owns the future even after its
                # request/replacement journal has been acknowledged and cleared.
                self.tuning_serial = serial
                if video_id is not None and intent is None:
                    s.edits.requested['play']['intent'] = self.ctx.bridge.begin_playback_intent()
                if video_id is not None:
                    s.edits.requested['play']['requested_at'] = requested_at
                self._wake(s)
        if changed:
            self._persist(s)
        return {**result, **self.status()} if result['ok'] else result

    def reserve_tuning(self):
        """Own Apply before its access check or catalog reads can wait."""
        with self.lock:
            self.tuning_serial = self.reserve_action()
            s = self.session
            # Observer progress can replace or clear the edit journal before
            # Apply gets the operation lock. The serial fences user actions.
            self.tuning_owner = (self.tuning_serial, ref(s) if s is not None else None,
                                 s.edits.song_continuation() if s is not None else None)
            return self.tuning_serial

    @work_span("radio: apply stream tuning", announce=True)
    def tune(self, values, *, serial=None):
        values = radio_tuning.controls(values)
        serial = self.reserve_tuning() if serial is None else serial
        if self.session and self.session.app_owned:
            with self.operation:
                s = self.session
                if serial != self.tuning_serial or not self._is_current(s):
                    return {'ok': False, 'tune_reason': 'superseded', **self.status()}
                try:
                    self.recordings.tune(s, values)
                except PlaybackUnavailable:
                    logger.debug('Radio tuning deferred before queue replacement', exc_info=True)
                    return {'ok': False, **self.status()}
                self._persist(s)
                self._wake(s)
                return {'ok': True, **self.status()}
        with self.lock:
            if serial != self.tuning_serial:
                return {"ok": False, "tune_reason": "superseded", **self.status()}
            self.tuning_pending = (serial, values)
        # Browser requests remain bounded; their worker waits cooperatively for
        # playlist ownership. A newer explicit action cancels this admission.
        try:
            if self.session is None:
                self.join(cancelled=SimpleNamespace(is_set=lambda: serial != self.tuning_serial or not self.work.accepting))
            while not self.operation.acquire(timeout=.05):
                if serial != self.tuning_serial or not self.work.accepting:
                    with self.lock:
                        if self.tuning_pending and self.tuning_pending[0] == serial:
                            self.tuning_pending = None
                    return {"ok": False, "tune_reason": "superseded", **self.status()}
        except BaseException:
            with self.lock:
                if self.tuning_pending and self.tuning_pending[0] == serial:
                    self.tuning_pending = None
            raise
        try:
            with self.lock:
                s = self.session
                admitted, owner, song = self.tuning_owner or (None, None, None)
                current = lambda: (s is self.session and serial == self.tuning_serial and s is not None
                                   and serial == admitted and (owner is None or owner() is s))
                if not current() or not self._is_current(s) or s.stop.is_set() or not s.directions:
                    logger.info("Radio tuning refused: reason=inactive_or_superseded serial=%d", serial)
                    return {"ok": False, "tune_reason": "superseded", **self.status()}
                unchanged = values == s.candidates.tuning
                previous_unconfirmed = self.tuning_unconfirmed
                self.tuning_unconfirmed = s
            # Reuse the prepared pools with the new source mix. This route runs
            # off the playback poll and never changes durable taste or play evidence.
            candidates = None
            owns_candidates = False
            applied = False
            try:
                if unchanged:
                    applied = True
                else:
                    with cancellable_work(lambda: not current() or s.stop.is_set()):
                        retune = getattr(s.candidates, 'for_tuning', None)
                        candidates = retune(values) if retune else None
                        if candidates is None:
                            candidates = RadioCandidates(self.ctx.store, self.ctx.now_fn(), values,
                                                         now_source=s.candidates)
                            owns_candidates = True
                    applied = self.listening.tune(s, candidates, current=current, song=song)
                if applied:
                    if not unchanged or previous_unconfirmed is s or self.persistence.transient is not None:
                        self._persist(s)
                    with self.lock:
                        self.tuning_unconfirmed = None
                        if self.tuning_pending and self.tuning_pending[0] == serial:
                            self.tuning_pending = None
                    self._wake(s)
                logger.info("Radio tuning result: serial=%d accepted=%s values=%s menu=%s",
                            serial, applied, values, s.directions.menu_id)
                return {"ok": applied, **({} if applied else {"tune_reason": "superseded"}), **self.status()}
            except WorkClosing:
                logger.info("Radio tuning superseded: serial=%d", serial)
                return {"ok": False, "tune_reason": "superseded", **self.status()}
            except Exception:
                logger.warning("Radio tuning failed: serial=%d values=%s", serial, values, exc_info=True)
                raise
            finally:
                with self.lock:
                    if not applied and (candidates is None or s.candidates is not candidates):
                        self.tuning_unconfirmed = previous_unconfirmed
                if not applied and owns_candidates and candidates.prepared is not None:
                    candidates.prepared.close()
        finally:
            with self.lock:
                if self.tuning_pending and self.tuning_pending[0] == serial:
                    self.tuning_pending = None
            self.operation.release()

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
                    launch = replace(pending, replay=True, recover_seeded=False, recover_navigation=False)
                elif launch_id in self.launch_receipts:
                    launch.replay = True
                    recovery = self.seeded_recovery
                    if recovery and recovery['launch_id'] == launch_id:
                        launch.recover_seeded = not self._seeded_launch_established(recovery['episode_id'])
                        launch.recover_navigation = launch.recover_seeded and not recovery.get('dispatch_started')
                    if not launch.recover_seeded:
                        launch.finished.set()
                else:
                    # A distinct Start supersedes Apply before its worker runs.
                    self.tuning_serial = self.reserve_action()
            owns_request = not launch.replay or launch.recover_seeded
            if owns_request:
                self.launch_requests[launch.cancelled] = launch
        try:
            yield launch
        finally:
            if owns_request:
                with self.lock:
                    self.launch_requests.pop(launch.cancelled, None)
                    launch.finished.set()

    def start(self, seed_video_id=None, local_date=None, menu_id=None, *, recording_key=None, playlist_id=None,
              intent=None, launch=None, seed_playback_id=None):
        with (nullcontext(launch) if launch is not None else self.launch_request()) as launch:
            if launch.recover_seeded:
                if intent is None and launch.recover_navigation and not launch.cancelled.is_set():
                    intent = self.ctx.bridge.begin_playback_intent()
                return self.recover_seeded_start(launch, intent)
            if launch.replay:
                return self.replay_start(launch)
            if intent is None and not launch.cancelled.is_set():
                intent = self.ctx.bridge.begin_playback_intent()
            started = None
            try:
                with self._launch_operation(launch.cancelled), cancellable_work(launch.cancelled.is_set):
                        if self.seed_menu_is_stale(menu_id):
                            return {'ok': False, 'refresh_seeds': True}
                        s = self.recordings.start(recording_key, video_id=seed_video_id, playlist_id=playlist_id,
                                                  menu_id=menu_id, local_date=local_date,
                                                  seed_started=bool(seed_playback_id))
                        s.seed_playback_id = seed_playback_id
                        s.playback_intent = intent
                        started = s
                        s.stop = launch.cancelled
                        if not self._reserve_launch(launch, s):
                            return {'ok': False}
                        with self.lock:
                            check_stopping()
                            previous, self.session = self.session, s
                            s.launch_id = launch.launch_id
                            if previous:
                                previous.request_stop(reason='replacement_session')
                                if previous.app_owned:
                                    previous.candidates.close()
                        self._persist(s)
                        choice = s.choices[s.selected[0]['key']]
                        if choice['menu_id'] != 'direct':
                            self.used_seed_menu = choice['menu_id']
                            self.ctx.store.settings.set_setting(USED_SEED_MENU, choice['menu_id'])
                            self.launch.record_seed_choice(choice['menu_id'], choice['option_id'],
                                                           s.episode_id, self.ctx.now_fn())
                        result = {'ok': True, **self.status(), 'entries': self.recordings.entries(
                            s, count=None if playlist_id is not None else 1)}
                # Playing acknowledgement owns the first background plan.
                # Even independent catalog work can delay audio startup by
                # competing with source resolution and the browser handoff.
                return result
            except WorkClosing:
                launch.cancelled.set()
                return {'ok': False, 'reason': 'Stopped during start.', **self.status()}
            finally:
                if started is not None and self.session is not started:
                    started.candidates.close()

    def _schedule_recording_directions(self, s):
        with self.lock:
            s.directions_initial_requested = True
            s.directions_pending = True
            if s.directions_worker_active or s.stop.is_set() or s is not self.session:
                return
            s.directions_worker_active = True
        try:
            self._schedule_steps(f'radio-directions-{id(s)}', self._plan_recording_directions(s))
        except Exception:
            with self.lock:
                s.directions_worker_active = False
                s.directions_initial_requested = False
            raise

    def _plan_recording_directions(self, s):
        """Prepare one current menu from the saved seed and later playback reports."""
        retry_seconds = 0.5
        attempts = 0
        completed = False
        try:
            while self.work.accepting and not s.stop.is_set():
                yield 0
                try:
                    cancelled = lambda: s.stop.is_set() or s is not self.session or not self.work.accepting
                    with self.work.worker_run('radio_directions'), cancellable_work(cancelled):
                        with self.lock:
                            if cancelled() or not s.directions:
                                return
                            s.directions_pending = False
                        attempts += 1
                        # Planning snapshots under the session lock, then does
                        # catalog work without holding playback's operation lock.
                        if self.listening.update(s, cancelled=cancelled):
                            check_stopping()
                            if cancelled():
                                return
                            filled = self._fill_recording_forward(s, max(0, s.position))
                            if filled and not cancelled():
                                self._publish_recording_mirror(s)
                            self._persist(s)
                            if attempts > 1:
                                logger.info('Radio recording directions recovered: episode=%s attempts=%d',
                                            s.episode_id, attempts)
                            with self.lock:
                                if not s.directions_pending:
                                    s.directions_worker_active = False
                                    completed = True
                                    return
                            retry_seconds = 0.5
                            continue
                        # A playback report can invalidate a snapshot. Retry
                        # against its new state in this same worker.
                except WorkClosing:
                    return
                except Exception:
                    if s.stop.is_set() or s is not self.session or not self.work.accepting:
                        return
                    logger.warning('Radio recording directions deferred: episode=%s attempt=%d retry_in=%.1fs',
                                   s.episode_id, attempts, retry_seconds, exc_info=True)
                # Stop and a newer Start can end retry waits without waiting
                # for another planning pass.
                yield retry_seconds
                retry_seconds = min(retry_seconds * 2, 30)
        finally:
            if not completed:
                with self.lock:
                    s.directions_worker_active = False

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

    def _publish_recording_mirror(self, s):
        mirror = self.ctx.store.playlists.mirror_state(s.local_id)
        if not mirror:
            return
        # Native autoplay has no subsequent /play dispatch to publish the
        # appended tail. Keep the existing provider playlist growing here.
        deadline = time.monotonic() + 5
        observe_only = False
        while True:
            if s is not self.session or s.stop.is_set():
                return
            outcome = self.ctx.store.playlists.reconcile_mirror(s.local_id,
                self.ctx.client_provider(), observe_only=observe_only)
            if outcome not in {'pending_update', 'advanced', 'changed'} or time.monotonic() >= deadline:
                break
            # Poll a write's readback without reapplying it to an unindexed
            # response. A newer local revision can still require another edit.
            observe_only = outcome == 'pending_update'
            # Re-read the saved queue before continuing an unfinished repair.
            time.sleep(.15)
            checkpoint()
            mirror = self.ctx.store.playlists.mirror_state(s.local_id)
            if not mirror:
                break

    def _dispatch_recording_boundary(self, s):
        """Give Music the pending edit without coupling selection to a reply."""
        mirror = self.ctx.store.playlists.mirror_state(s.local_id)
        if mirror and mirror['mirror_baseline']:
            self._observe_recording_queue(s, mirror, json.loads(mirror['mirror_baseline']),
                                          publishing=True, replacing=True, dispatch=True)

    def _sync_recording_queue(self, s):
        """Refresh Music's loaded tail from the ordinary playlist, without Play."""
        if s is not self.session or s.stop.is_set():
            return
        mirror = self.ctx.store.playlists.mirror_state(s.local_id)
        if not mirror:
            return
        baseline = json.loads(mirror['mirror_baseline']) if mirror['mirror_baseline'] else None
        if mirror['mirror_attempt'] or not baseline or baseline.get('local_revision') != mirror['local_revision']:
            if baseline:
                # Arm the media boundary before a provider write can wait. This
                # still describes the last confirmed queue; it cannot authorize
                # playback of the replacement until publication is confirmed.
                self._observe_recording_queue(s, mirror, baseline, publishing=True)
            self._publish_recording_mirror(s)
            mirror = self.ctx.store.playlists.mirror_state(s.local_id)
            baseline = json.loads(mirror['mirror_baseline']) if mirror and mirror['mirror_baseline'] else None
        if (not mirror or not baseline or mirror['mirror_attempt']
                or baseline.get('local_revision') != mirror['local_revision']):
            return
        self._observe_recording_queue(s, mirror, baseline)

    def _observe_recording_queue(self, s, mirror, baseline, *, publishing=False, replacing=False, dispatch=False):
        if s is not self.session or s.stop.is_set():
            return
        playing = self.playback.current(allow_ended=True)
        same_playlist = (playing.get('playlist_ytm_id') or '').removeprefix('RDAMPL') == mirror['provider_playlist_id']
        # The seed deliberately started before this mirror existed. Attach the
        # confirmed saved queue to that exact output; never navigate/replay it.
        seed_playback = ((playing['video_id'], s.seed_playback_id)
            if (not publishing and not same_playlist and s.position == 0 and s.seed_playback_id
                and playing.get('playback_id') == s.seed_playback_id and baseline['items']
                and baseline['items'][0]['video_id'] == playing.get('video_id')
                and (s.playback_intent is None or self.ctx.bridge.playback_intent_current(s.playback_intent))) else None)
        if ((not playing.get('output_ready') and not playing.get('ended')) or playing.get('brand_known') is not True
                or not (same_playlist or seed_playback)
                or resolve_identity(self.ctx.store, playing.get('brand_id') or '') != mirror['account_id']):
            return
        advance_from = None
        playlist = self.ctx.store.playlists.device_playlist(s.local_id)
        if playlist and 0 <= s.position < len(playlist['entries']) - 1:
            current, following = playlist['entries'][s.position:s.position + 2]
            index = next((i for i, item in enumerate(baseline['items'])
                          if item['local_id'] == current['id']), None)
            if publishing:
                if (index is None or (not replacing and index + 1 < len(baseline['items'])
                        and baseline['items'][index + 1]['local_id'] == following['id'])):
                    return
                advance_from = (index, playing.get('brand_id') or '')
            elif (index is not None and index + 1 < len(baseline['items'])
                    and baseline['items'][index + 1]['local_id'] == following['id']
                    and self.recordings.entries(s, position=s.position + 1, count=1)[0]['source'] == 'youtube'):
                # Music may keep an old loaded tail after a confirmed edit.
                # Give its existing companion the exact next native occurrence;
                # a local successor must still use the shared app player.
                advance_from = (index, playing.get('brand_id') or '')
        if publishing and advance_from is None:
            return
        request = PlaybackRequest(mirror['provider_playlist_id'],
            tuple(item['video_id'] for item in baseline['items']), refresh=not publishing,
            advance_from=advance_from, publication_pending=publishing, seed_playback=seed_playback)
        if dispatch:
            self.playback.dispatch(request)
            return
        try:
            observed = self.playback.observe(request)
        except PlaybackUnavailable:
            logger.debug('Radio native queue refresh deferred', exc_info=True)
            return
        if publishing:
            return
        state = observed.state
        signature = (mirror['local_revision'], (state.get('player') or {}).get('video_id'),
                     state.get('playback_synced'), state.get('refresh'))
        if signature != s.observer_report:
            s.observer_report = signature
            native = state.get('native') or {}
            logger.info('Radio native queue: episode=%s local_playlist=%s playlist=%s current=%s '
                        'synced=%s refresh=%s saved_count=%s native_count=%s selected_index=%s selected=%s',
                        s.episode_id, s.local_id, mirror['provider_playlist_id'], *signature[1:],
                        len(baseline['items']), len(native.get('videoIds') or []),
                        native.get('selectedIndex'), native.get('selectedItem'))
        # Clear retired occurrences only after positive native readback of this
        # exact saved revision. A delayed reply must not clear a newer edit.
        if state.get('playback_synced') and self.operation.acquire(blocking=False):
            try:
                latest = self.ctx.store.playlists.mirror_state(s.local_id)
                if latest and latest['local_revision'] == mirror['local_revision']:
                    with self.lock:
                        s.edits.recent_states = [past for past in s.edits.recent_states if 'occurrences' not in past]
            finally:
                self.operation.release()

    def observe_playback(self, playing, *, wait=True):
        """Consume Now Playing directly; no browser acknowledgement owns Music."""
        from yt_playlist.web.context import Ctx

        with RequestRead(self.ctx.store).entered() as reader:
            # Open the reader before taking live state. In-memory test stores
            # copy committed data under the DB lock; the writer may itself be
            # waiting to snapshot live state for a checkpoint.
            reader.view()
            with self.lock:
                entry = Ctx.playback_commands(self.ctx).native_radio_entry(playing)
                if entry is None:
                    s = self.session
                    # Ordinary YouTube playback needs no On Air writer job.
                    # Admit repair only for output from this owned playlist.
                    if (s is None or not s.app_owned or not self._is_current(s)
                            or not self.recordings.owns_output(s, playing,
                                resolve_identity(self.ctx.store, playing.get('brand_id') or ''))):
                        return
        if entry is not None:
            return self.recording_transition(entry['radio']['episode_id'], entry['occurrenceId'],
                                             observed=playing, wait=wait)
        # The provider can play a retired or previously unknown song while a
        # stream edit is in flight. Queue its reconciliation on the frontend
        # writer; never reject reality because it differs from the chosen head.
        if (playing.get('output_ready') and playing.get('brand_known') is True
                and not any(playing.get(key) for key in ('paused', 'ended', 'muted', 'tab_muted'))):
            pending = self.work.submit(self._adopt_unexpected_playback, playing)
            if wait:
                return pending.result()
            pending.add_done_callback(self._recording_progress_finished)

    def _adopt_unexpected_playback(self, playing):
        from yt_playlist.web.context import Ctx

        with self.operation:
            s = self.session
            if (s is None or not s.app_owned or not self._is_current(s)
                    or self._observed_occurrence(self._playing()) != self._observed_occurrence(playing)
                    or not self.recordings.owns_output(s, playing,
                        resolve_identity(self.ctx.store, playing.get('brand_id') or ''))):
                return {'ok': False}
            # A prior heartbeat may have completed this same reconciliation.
            entry = Ctx.playback_commands(self.ctx).native_radio_entry(playing)
            if entry is None:
                entry = self.recordings.adopt_output(s, playing)
            else:
                self.recordings.restore_native_occurrence(s, entry['occurrenceId'], playing,
                    resolve_identity(self.ctx.store, playing.get('brand_id') or ''))
            self.recordings.observe(s, entry['occurrenceId'])
            self._persist(s)
            self._wake(s)
            return {'ok': True}

    @staticmethod
    def _observed_occurrence(playing):
        return (playing.get('video_id'), playing.get('playback_id'), playing.get('playlist_ytm_id'),
                playing.get('brand_id'), (playing.get('queue_item') or {}).get('index'))

    def recording_transition(self, episode_id, occurrence_id, *, advance=False, unplayed=False, unplayed_reason=None,
                             observed=None, wait=True):
        # Queue progression comes BEFORE preparation. Do not submit this read
        # or the live playing acknowledgement to the coordinator: a candidate
        # factory can be busy there while the next song is already saved.
        # Serving that song is not a listen. Only a playing observation moves
        # live history; its checkpoint and future preparation are queued below.
        reader = nullcontext() if self.work.coordinator.current else RequestRead(self.ctx.store).entered()
        with reader as scope:
            if scope is not None:
                scope.view()
            result = self._prepared_recording_transition(episode_id, occurrence_id,
                advance=advance, unplayed=unplayed, unplayed_reason=unplayed_reason, observed=observed)
        if result is not None:
            return result
        args = dict(advance=advance, unplayed=unplayed, unplayed_reason=unplayed_reason, observed=observed)
        if self.work.coordinator.current:
            return self._recording_transition(episode_id, occurrence_id, **args)
        pending = self.work.submit(self._recording_transition, episode_id, occurrence_id, **args)
        # The socket must keep receiving control replies even when a retired
        # native occurrence needs a coordinator-owned playlist repair.
        if wait:
            return pending.result()
        pending.add_done_callback(self._recording_progress_finished)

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

    def _prepared_recording_transition(self, episode_id, occurrence_id, *, advance, unplayed,
                                       unplayed_reason, observed):
        with self.lock:
            s = self.session
            if s is None:
                return None  # Rejoining the saved session belongs to the worker.
            if not s.app_owned or s.episode_id != episode_id or not self._is_current(s):
                return {'ok': False, 'entries': [], **self.status()}
            if observed is not None and self._observed_occurrence(self._playing()) != self._observed_occurrence(observed):
                return {'ok': False, 'entries': []}
            if advance and unplayed and unplayed_reason not in {
                    'media_decode', 'media_unsupported', 'youtube_unplayable',
                    'Radio occurrence has no playable source'}:
                logger.info('Radio continuation rejected: unsupported unplayed reason '
                            'episode=%s occurrence=%s reason=%r', episode_id, occurrence_id, unplayed_reason)
                return {'ok': False, 'entries': [], **self.status()}
            playlist = self.ctx.store.playlists.device_playlist(s.local_id)
            rows = playlist['entries'] if playlist else []
            index = next((i for i, row in enumerate(rows) if row['id'] == occurrence_id), None)
            if advance:
                if index is None or index + 1 >= len(rows):
                    return None
                if unplayed:
                    self.recordings.reconcile_if_needed(s)
                    track = s.tracks[index]
                    if not any(heard['key'] == track['key'] for heard in s.heard):
                        track['unplayed'] = True
                        self.work.submit(self._save_recording_progress, s).add_done_callback(
                            self._recording_progress_finished)
                        self.recordings.schedule_directions(s)
                return {'ok': True, 'entries': self.recordings.entries(s, position=index + 1, count=1)}
            if index is None:
                return None  # Restoring retired output writes the saved playlist.
            if observed is None:
                from yt_playlist.web.context import Ctx
                actual = Ctx.playback_commands(self.ctx).native_radio_entry(self._playing())
                if actual is not None and actual['occurrenceId'] != occurrence_id:
                    return {'ok': True, **self.status()}
            elif index == s.position:
                return {'ok': True}
            self.recordings.reconcile_if_needed(s)
            changed = index != s.position
            seed_menu_ready = s.position < 0 and index == 0 and any(s.directions.slots)
            self.recordings.observe(s, occurrence_id, prepare=False)
            prepare = (changed and not seed_menu_ready or
                       len(s.tracks) < index + 3 and not s.directions_worker_active)
            self.work.submit(self._save_recording_progress, s).add_done_callback(
                self._recording_progress_finished)
            # Publish the pending preparation immediately, but queue its work
            # only AFTER the urgent progress save. The single worker therefore
            # saves useful progress before entering a potentially slow model.
            if prepare:
                self.recordings.schedule_directions(s)
            return {'ok': True, **self.status()}

    def _recording_transition(self, episode_id, occurrence_id, *, advance=False, unplayed=False,
                              unplayed_reason=None, observed=None):
        started_at = time.monotonic()
        if self.session is None:
            self.join()
        with self.operation:
            s = self.session
            if not s or not s.app_owned or s.episode_id != episode_id or not self._is_current(s):
                logger.info('Radio transition rejected: episode=%s current_episode=%s '
                            'local_playlist=%s stopped=%s advance=%s', episode_id,
                            s.episode_id if s else None, s.local_id if s else None,
                            s.stopped_by_user if s else None, advance)
                return {'ok': False, 'entries': [], **self.status()}
            if observed is not None:
                # A later song/command may have arrived while this event waited.
                # Repeated heartbeats naturally retry an unfinished update.
                if self._observed_occurrence(self._playing()) != self._observed_occurrence(observed):
                    return {'ok': False, 'entries': []}
            # A missing startup confirmation is not evidence that a song is
            # unplayable. Retained browser documents can still send the old
            # timeout continuation; reject it before changing the saved queue.
            if advance and unplayed and unplayed_reason not in {
                    'media_decode', 'media_unsupported', 'youtube_unplayable',
                    'Radio occurrence has no playable source'}:
                logger.info('Radio continuation rejected: unsupported unplayed reason '
                            'episode=%s occurrence=%s reason=%r', episode_id, occurrence_id, unplayed_reason)
                return {'ok': False, 'entries': [], **self.status()}
            try:
                # An append may have committed even when its checkpoint reply
                # failed. The same occurrence must reuse that saved successor.
                self.recordings.reconcile_if_needed(s)
                if not advance:
                    playing = self._playing()
                    if observed is None:
                        from yt_playlist.web.context import Ctx
                        actual = Ctx.playback_commands(self.ctx).native_radio_entry(playing)
                        if actual is not None and actual['occurrenceId'] != occurrence_id:
                            return {'ok': True, **self.status()}
                    if (playing.get('output_ready') and playing.get('brand_known') is True
                            and not any(playing.get(key) for key in ('paused', 'ended', 'muted', 'tab_muted'))):
                        self.recordings.restore_native_occurrence(s, occurrence_id, playing,
                            resolve_identity(self.ctx.store, playing.get('brand_id') or ''))
                    if observed is not None and self.recordings._index(s, occurrence_id) == s.position:
                        return {'ok': True}
                entries = self.recordings.advance(s, occurrence_id, unplayed=unplayed) if advance else None
                if not advance:
                    index = self.recordings.observe(s, occurrence_id)
                    # Native YouTube autoplay has already started this song.
                    # Its playing observation replenishes the same queue;
                    # it does not require an app-issued end/next command.
                    if len(s.tracks) < index + 3 and not s.directions_worker_active:
                        self._schedule_recording_directions(s)
                    # Reconciliation is a local writer job. The monitor owns
                    # provider publication, after this turn releases the writer.
            except PlaylistPending:
                self._persist(s)
                self._wake(s)
                return {'ok': False, 'entries': [], **self.status()}
            except ValueError:
                logger.debug('Radio occurrence no longer available', exc_info=True)
                return {'ok': False, 'entries': []}
            self._persist(s)
            self._wake(s)
            logger.info('Radio transition saved: episode=%s local_playlist=%s occurrence=%s '
                        'position=%s advance=%s unplayed=%s reason=%r entries=%s elapsed=%.3fs',
                        episode_id, s.local_id, occurrence_id, s.position, advance, unplayed,
                        unplayed_reason if unplayed else None,
                        len(entries) if entries is not None else None, time.monotonic() - started_at)
            return {'ok': True, **self.status(), **({'entries': entries} if entries is not None else {})}

    def recording_resume(self, playlist_id, episode_id, position):
        if self.session is None:
            self.join()
        with self.operation:
            s = self.session
            if (not s or not s.app_owned or not self._is_current(s) or s.episode_id != episode_id
                    or s.local_id != playlist_id or not 0 <= position <= s.furthest):
                return {'ok': False}
            return {'ok': True, **self.status(), 'entries': self.recordings.entries(s, position=position)}

    def replay_start(self, launch):
        """Read the original result without reserving playback command order."""
        try:
            with cancellable_work(launch.cancelled.is_set):
                while not launch.finished.wait(.05):
                    check_stopping()
        except WorkClosing:
            return {'ok': False, 'reason': 'Stopped during start.', **self.status()}
        with self.lock:
            s = self.session
            episode = self.launch_receipts.get(launch.launch_id)
            if (self.seeded_recovery and self.seeded_recovery['episode_id'] == episode
                    and not self._seeded_launch_established(episode)):
                return {'ok': False, 'launch_outcome': 'uncertain', **self.status()}
            if s is not None and s.episode_id == episode and not launch.cancelled.is_set():
                if s.stopped_by_user or s.halted:
                    return {'ok': False, 'reason': s.error or 'Stopped during start.', **self.status()}
                return {'ok': True, 'joined': True, **self.status(),
                        **({'entries': self.recordings.entries(s, position=max(0, s.position))} if s.app_owned else {})}
        if s is None and episode is not None and not launch.cancelled.is_set():
            self.join()
            with self.lock:
                s = self.session
                if s and s.app_owned and s.episode_id == episode and not s.stopped_by_user:
                    return {'ok': True, 'joined': True, **self.status(),
                            'entries': self.recordings.entries(s, position=max(0, s.position))}
            with self.ctx.store.read_view() as reader:
                try:
                    saved = self.persistence.view(reader)
                except (ValueError, KeyError, TypeError):
                    saved = None
            with self.lock:
                if (self.session is None and not launch.cancelled.is_set()
                        and saved and saved.get('episode_id') == episode):
                    if saved.get('stopped') or saved.get('halted'):
                        return {'ok': False, 'reason': saved.get('error') or 'Stopped during start.'}
                    active = bool(saved.get('app_owned') or saved.get('playlist')
                                  and self._playing().get('playlist_ytm_id') == saved['playlist'])
                    return {'ok': True, 'joined': True, **saved_view(saved, active=active)}
                if self.session is None and not launch.cancelled.is_set() and saved is None:
                    # A reservation without a checkpoint does not prove the provider write failed.
                    return {'ok': False, 'launch_outcome': 'uncertain', **self.status()}
        return {'ok': False, 'reason': 'This Radio start has already been handled.', **self.status()}

    def _seeded_launch_established(self, episode):
        s = self.session
        return ((self.persistence.revision is not None and self.persistence.revision[0] == episode)
                or (s is not None and s.episode_id == episode and s.monitoring and not s.halted))

    def recover_seeded_start(self, launch, intent):
        cancelled = launch.cancelled
        pending = {'ok': False, 'launch_outcome': 'uncertain'}
        stopped = {'ok': False, 'reason': 'Stopped during start.'}
        try:
            with cancellable_work(cancelled.is_set), self._launch_operation(cancelled):
                with self.lock:
                    recovery = self.seeded_recovery
                    if not recovery or recovery['launch_id'] != launch.launch_id:
                        return {**stopped, **self.status()}
                if not self.ctx.bridge.connected:
                    return {**pending, **self.status()}
                try:
                    dispatch_started = recovery.get('dispatch_started')
                    playlist = recovery.get('playlist')
                    if dispatch_started and not self._playing_seed(recovery, playlist):
                        return {**pending, **self.status()}
                    _, client = client_for(self.ctx.store, self.ctx.client_provider(), account_id=recovery['identity'])
                    s = self.launch.restore_seeded(recovery, client, RadioCandidates)
                    if not playlist:
                        playlist = self.launch.find_seeded(s)
                        if playlist and not self._update_seeded_dispatch(recovery, playlist, cancelled, started=False):
                            return {**pending, **self.status()}
                except WorkClosing:
                    raise
                except Exception as exc:
                    logger.debug('Radio create readback deferred: %s', type(exc).__name__)
                    return {**pending, **self.status()}
                if not playlist or not self.ctx.bridge.connected:
                    return {**pending, **self.status()}
                already_playing = self._playing_seed(recovery, playlist)
                if already_playing and not dispatch_started:
                    if not self._update_seeded_dispatch(recovery, playlist, cancelled, started=True):
                        return {**pending, **self.status()}
                    dispatch_started = True
                with self.lock:
                    if cancelled.is_set() or self.seeded_recovery is not recovery:
                        return {**stopped, **self.status()}
                    already_playing = already_playing and self._playing_seed(recovery, playlist)
                    if dispatch_started and not already_playing:
                        return {**pending, **self.status()}
                    if self.session:
                        self.session.stop.set()
                    self.session = s
                    s.stop = cancelled
                    s.playback_intent = intent
                    s.trace_launch_id = launch.launch_id if launch.trace else None
                    self.launch.accept_seeded(s, playlist)
                    s.playback_confirmed = already_playing
                if not already_playing and not self._handoff_seeded(s, recovery):
                    with self.lock:
                        s.playlist = None
                        if not s.stopped_by_user:
                            s.move(Phase.CONFLICT)
                    return {**(stopped if cancelled.is_set() else pending), **self.status()}
                if cancelled.is_set():
                    return {**stopped, **self.status()}
                self._record_seed_choice(s, recovery['requested_at'])
                self._wake(s)
                self._start_monitor(s)
                return {'ok': True, 'joined': True, **self.status()}
        except WorkClosing:
            return {**stopped, **self.status()}

    def _playing_seed(self, recovery, playlist):
        playing = self._playing()
        return bool(playlist and playing.get('playlist_ytm_id') == playlist
                    and playing.get('video_id') == recovery['seed']['video_id'])

    def _update_seeded_dispatch(self, recovery, playlist, cancelled, *, started, was_started=False):
        if cancelled.is_set():
            return False
        if not self.ctx.store.radio_checkpoints.update_seeded_dispatch(
                recovery['launch_id'], playlist, started=started, was_started=was_started):
            return False
        with self.lock:
            if self.seeded_recovery is recovery and not cancelled.is_set():
                recovery.update(playlist=playlist, dispatch_started=started)
                return True
        return False

    def _take_seeded_recovery(self, launch_id):
        claimed = self.ctx.store.radio_checkpoints.take_seeded_launch(launch_id)
        with self.lock:
            if self.seeded_recovery and self.seeded_recovery['launch_id'] == launch_id:
                self.seeded_recovery = None
        return claimed

    def _reserve_launch(self, launch, session, *, seeded_recovery=None):
        cancelled = launch.cancelled
        reserved = False
        try:
            with cancellable_work(cancelled.is_set):
                with self.lock:
                    recovery = self.seeded_recovery
                    clear_seeded = recovery is not None and recovery['episode_id'] != session.episode_id
                reserved = self.persistence.reserve_launch(launch.launch_id, session.episode_id,
                    clear_seeded=clear_seeded, seeded_recovery=seeded_recovery)
                if reserved:
                    with self.lock:
                        if seeded_recovery is not None or clear_seeded:
                            self.seeded_recovery = seeded_recovery if not cancelled.is_set() else None
                        if launch.launch_id is not None:
                            self.launch_receipts[launch.launch_id] = session.episode_id
        finally:
            # Stop may run between the commit and publishing the live reservation.
            if reserved and seeded_recovery is not None and cancelled.is_set():
                self._take_seeded_recovery(launch.launch_id)
        return reserved

    def _start(self, seed_video_id, local_date, menu_id, *, playlist_id, intent, launch):
        cancelled = launch.cancelled
        # With no native playlist there is nothing to restore or adopt for an
        # explicit selection. Persistence already holds the checkpoint revision.
        playing = self._playing().get('playlist_ytm_id')
        if playlist_id is None and (not seed_video_id or (playing and (playing != self.checked_playlist or self.active))):
            with cancellable_work(cancelled.is_set):
                self.join(cancelled=cancelled)
        with self._launch_operation(cancelled):
            day = date.fromisoformat(local_date) if local_date else datetime.fromtimestamp(self.ctx.now_fn()).date()
            with self.lock:
                s = self.session
                joined = playlist_id is None and self._is_current(s)
            if joined:
                if seed_video_id and menu_id:
                    current_menu, _ = self._seed_offer(self.ctx.store)
                    if menu_id != current_menu or menu_id == self.used_seed_menu:
                        return {'ok': False, 'refresh_seeds': True, **self.status()}
                if not self._reserve_launch(launch, s):
                    return {'ok': False, 'reason': 'This Radio start has already been handled.'}
                with self.lock:
                    # A distinct join can take ownership of a handoff that is
                    # still unsent. A replay exits before reserving an intent.
                    if s.playback_intent is not None and not s.launch_sent and not s.playback_confirmed:
                        s.playback_intent = max(s.playback_intent, intent)
                        self._handoff_start(s)
                    return {"ok": True, "joined": True, **self.status()}
            if not self.ctx.bridge.connected:
                return {"ok": False, "reason": "Connect the YouTube Music extension first."}
            try:
                candidates = None
                try:
                    # Cancellation applies to disposable reads and planning.
                    # Once creation starts, uncertain writes still drain through
                    # their existing confirmation and checkpoint protocol.
                    with cancellable_work(cancelled.is_set), work_span('radio: resolve startup inputs', announce=True):
                        store = self.ctx.store
                        clients = self.ctx.client_provider()
                        known = bool(seed_video_id or playlist_id is not None)
                        source_queue = None
                        s = None
                        if known:
                            with store.read_view(seconds=None) as reader:
                                offer = None
                                if seed_video_id and menu_id:
                                    current_menu, offer = self._seed_offer(reader)
                                    if (menu_id != current_menu or menu_id == self.used_seed_menu
                                            or all(track['video_id'] != seed_video_id for track in offer)):
                                        return {'ok': False, 'refresh_seeds': True, **self.status()}
                                identity, client = client_for(reader, clients)
                                if playlist_id is not None:
                                    source_queue = reader.radio_catalog.playlist_queue(playlist_id)
                                    if source_queue is None:
                                        raise ValueError("That playlist no longer exists. Choose another playlist.")
                                    if not source_queue:
                                        raise ValueError("This playlist has no playable songs. Choose another playlist.")
                                s = self.launch.resolve_known(reader, client, identity, day,
                                    source_queue=source_queue, playlist_id=playlist_id,
                                    seed_video_id=seed_video_id, menu_id=menu_id,
                                    offer=offer, factory=RadioCandidates)
                        else:
                            identity, client = client_for(store, clients)
                        if s is None and not (seed_video_id and menu_id):
                            candidates = RadioCandidates(store, self.ctx.now_fn(), initial_queue=known)
                            s = self.launch.resolve(candidates, client, identity, day, source_queue=source_queue,
                                seed_video_id=seed_video_id, playlist_id=playlist_id, menu_id=menu_id)
                except BaseException:
                    if candidates is not None:
                        candidates.close()
                    raise
            except ValueError as exc:
                return {"ok": False, "reason": str(exc)}
            if s is None:
                if candidates is not None:
                    candidates.close()
                return {"ok": False, "refresh_seeds": True, **self.status()}
            recovery = None
            if s.seeded_launch and launch.launch_id is not None:
                recovery = {'launch_id': launch.launch_id, 'episode_id': s.episode_id,
                            'identity': s.identity, 'title': s.title, 'seed': s.selected[0],
                            'choices': s.choices, 'started_at': s.started_at, 'requested_at': launch.requested_at}
            try:
                reserved = self._reserve_launch(launch, s, seeded_recovery=recovery)
            except BaseException:
                s.candidates.close()
                raise
            if not reserved:
                s.candidates.close()
                return {'ok': False, 'reason': 'This Radio start has already been handled.'}
            with self.lock:
                if cancelled.is_set():
                    s.candidates.close()
                    return {'ok': False, 'reason': 'Stopped during start.'}
                if self.session:
                    self.session.stop.set()
                s.stop = cancelled
                s.launch_id = launch.launch_id
                s.trace_launch_id = launch.launch_id if launch.trace else None
                s.playback_intent = intent
                self.session = s
            try:
                if s.seeded_launch:
                    try:
                        playlist = self.launch.create_seeded(s)
                    except SeededCreateUncertain:
                        raise
                    except Exception:
                        if recovery is not None:
                            self._take_seeded_recovery(launch.launch_id)
                        raise
                    if recovery is not None and not self._update_seeded_dispatch(recovery, playlist, cancelled, started=False):
                        return {'ok': False, 'reason': 'Stopped during start.', **self.status()}
                    self.launch.accept_seeded(s, playlist)
                    if recovery is None:
                        with self.lock:
                            self._handoff_start(s)
                    elif not self._handoff_seeded(s, recovery):
                        if cancelled.is_set():
                            return {'ok': False, 'reason': 'Stopped during start.', **self.status()}
                        with self.lock:
                            if self.seeded_recovery is recovery:
                                raise SeededCreateUncertain('YouTube Music did not confirm the playback handoff.')
                    if cancelled.is_set():
                        return {'ok': False, 'reason': 'Stopped during start.', **self.status()}
                    self._record_seed_choice(s, launch.requested_at)
                else:
                    if seed_video_id and playlist_id is None:
                        self._record_seed_choice(s, launch.requested_at)
                    if not self.launch.create(s, from_playlist=playlist_id is not None):
                        return {"ok": False, "reason": "Stopped during start."}
                    if not s.stop.is_set():
                        try:
                            self._complete_start(s)
                        except PlaylistPending:
                            self._persist(s)
                if s.stop.is_set():
                    self._persist(s)
                    return {"ok": False, "reason": "Stopped during start."}
                if s.seeded_launch or s.initial_queue_maximum is not None or getattr(s.candidates, 'lazy_modes', ()):
                    self._wake(s)
                self._start_monitor(s)
            except SeededCreateUncertain as exc:
                logger.warning('Radio seeded start unconfirmed: launch=%r', launch.launch_id, exc_info=True)
                with self.lock:
                    if not s.stopped_by_user:
                        s.move(Phase.CONFLICT)
                if not cancelled.is_set():
                    return {'ok': False, 'launch_outcome': 'uncertain', 'reason': str(exc), **self.status()}
                return {'ok': False, 'reason': 'Stopped during start.', **self.status()}
            except WorkClosing:
                # A new launch may be deferred while its local playlist cannot
                # be saved. Leave no technical failure on the Radio surface.
                with self.lock:
                    s.stop.set()
                raise
            except Exception as exc:
                logger.warning("Radio Session start failed", exc_info=True)
                with self.lock:
                    s.error = str(exc)
                    if not s.stopped_by_user:
                        s.move(Phase.CONFLICT)
                    recoverable = recovery is not None and self.seeded_recovery is recovery and not cancelled.is_set()
                    if not recoverable:
                        s.stop.set()
                if recoverable:
                    return {'ok': False, 'launch_outcome': 'uncertain', **self.status()}
                try:
                    self._persist(s)
                except Exception:
                    logger.warning("Radio start checkpoint could not be saved", exc_info=True)
                return {"ok": False, "reason": str(exc), **self.status()}
            finally:
                if s.seeded_launch and s.playlist and not s.monitoring:
                    self.launch.retain_seeded(s.playlist)
                if s.local_id is not None and not s.monitoring:
                    # A stopped launch no longer owns the pending mirror write.
                    self.ctx.store.playlists.release_radio_launch(s.local_id)
                with self.lock:
                    s.settle()
                if s.local_id is not None and s.save_effects:
                    self._record_launch_save(s)
            return {"ok": True, **self.status()}

    def _record_launch_save(self, s):
        keys, s.save_effects = s.save_effects, ()
        try:
            self.work.submit(measurement.record_action, self.ctx.store, 'save', self.ctx.now_fn(),
                             keys=keys, event_id=f'generate:{s.playlist}', generated=True, prune=False)
        except WorkClosing:
            pass

    def _record_seed_choice(self, s, requested_at):
        choice = s.choices[s.selected[0]['video_id']]
        menu_id = choice['menu_id']
        if menu_id == 'direct':
            return
        with self.lock:
            self.used_seed_menu = menu_id
        if not self.ctx.store.activity_paused:
            try:
                self.ctx.store.settings.set_setting(USED_SEED_MENU, menu_id)
            except (sqlite3.Error, WorkBudgetExceeded):
                logger.warning('Could not save the used On Air offer', exc_info=True)
        args = (menu_id, choice['option_id'], s.episode_id,
                s.started_at if requested_at is None else requested_at)
        self.launch.record_seed_choice(*args)

    def _complete_start(self, s):
        prepared = self.launch.confirm(s)
        with work_span('radio: publish confirmed startup', announce=True):
            with self.lock:
                # Confirmation may have yielded to Stop or a different tune.
                # Keep its remote receipt, but never revive the displaced session.
                if s is not self.session or s.stop.is_set():
                    return
                self.launch.accept(s, prepared)
            self._persist(s)
        with self.lock:
            self._handoff_start(s)
        # The adaptive monitor observes playback and builds its first menu
        # from the confirmed queue and the song the player actually started.
        if s.initial_queue_maximum is None and not getattr(s.candidates, 'lazy_modes', ()):
            self.listening.initial_directions(s)
            self._persist(s)

    def _handoff_seeded(self, s, recovery):
        claimed = False

        def prepare():
            nonlocal claimed
            claimed = self._update_seeded_dispatch(recovery, s.playlist, s.stop, started=True)
            return claimed

        try:
            if self._handoff_start(s, prepare=prepare):
                return True
        except BridgeError as exc:
            with self.lock:
                s.launch_sent = False
            if exc.outcome != 'not-dispatched':
                return False
        # Only a definite pre-queue rejection can release the dispatch claim.
        if not self.ctx.bridge.playback_intent_current(s.playback_intent):
            self._take_seeded_recovery(recovery['launch_id'])
        elif claimed:
            self._update_seeded_dispatch(recovery, s.playlist, s.stop, started=False, was_started=True)
        return False

    def _handoff_start(self, s, *, prepare=None):
        """Send the confirmed initial queue once; only a rejected intent may retry.

        A queued or uncertain delivery must never be repeated by a joining
        request, preparation retry or restored session.
        """
        with self.lock:
            if (s is not self.session or s.stop.is_set() or s.launch_sent
                    or s.playback_confirmed or s.playback_intent is None
                    or s.initial_tracks or not s.tracks):
                return False
            s.launch_sent = True
            playlist, video, intent = s.playlist, s.tracks[0]['video_id'], s.playback_intent
        sent = self.playback.navigate(playlist, video, intent=intent, launch_id=s.trace_launch_id,
                                      prepare=prepare, cancelled=s.stop.is_set)
        if sent is False:
            with self.lock:
                s.launch_sent = False
            return False
        if s.trace_launch_id:
            logger.info('Radio launch timing: launch=%r stage=navigate_queued playlist=%s video=%s',
                        s.trace_launch_id, playlist, video)
        return True

    def _recover(self, s):
        """Reconcile our in-flight write without discarding unrelated saved edits."""
        result = self.mutations.recover(self._target(s), s.edits, s.playlist_view(self.ctx.now_fn()))
        self._apply_mutation_result(s, result)
        self._persist(s)
        if result.status != 'confirmed':
            return False
        s.move(s.running_phase())
        s.error = None
        return True

    def _monitor(self, s):
        def song_requested():
            return bool(s.requested_direction and s.requested_direction.get('play')
                        or s.replacement and s.replacement.play)

        try:
            while not s.stop.is_set():
                yield 0 if s.wake.is_set() else 2
                s.wake.clear()
                if s.stop.is_set() or not self.work.accepting or not self.ctx.bridge.connected:
                    break
                serial = self.tuning_serial

                def planning_cancelled():
                    return serial != self.tuning_serial or self.tuning_pending is not None or s.stop.is_set()

                try:
                    if s.playback_confirmed and not s.seeded_launch and not song_requested():
                        self._refresh_now(s)
                    # Only this coordinator runs maintenance. Live-state locks
                    # protect short publications; none may span browser waits.
                    with self.work.worker_run('radio_session'):
                        if s is not self.session or s.stop.is_set():
                            break
                        if s.seeded_launch and s.furthest < 0 and time.monotonic() >= s.preparation_deadline:
                            raise PlaylistChanged('YouTube Music did not confirm the starting playlist.')
                        if planning_cancelled():
                            continue
                        if s.initial_tracks:
                            self._complete_start(s)
                            continue  # The completed start already saved its checkpoint.
                        else:
                            try:
                                self.listening.observe(s, planning_cancelled=planning_cancelled)
                            except WebSocketDisconnect:
                                if (s.stop.is_set() or self.work.closing_reason == 'shutdown'
                                        or not self.ctx.bridge.connected):
                                    break
                                raise
                            if planning_cancelled() or s is not self.session:
                                continue
                            if s.halted:
                                # A conflict pauses mutations, not the radio UI.
                                # Resume only after readback returns to a state
                                # owned by this transaction; never overwrite an edit.
                                if not self._recover(s):
                                    continue
                            # A click may have arrived during the browser reply
                            # or metadata work. Recheck before each maintenance
                            # phase rather than using the start-of-pass value.
                            if planning_cancelled():
                                continue
                            if not s.seeded_launch and not song_requested():
                                self.listening.refresh_metadata(s)
                            if planning_cancelled():
                                continue
                            if not s.seeded_launch and not song_requested():
                                self._refresh_candidates(s)
                            try:
                                self._advance(s, planning_cancelled=planning_cancelled)
                            finally:
                                if not song_requested():
                                    self.listening.fill_tuned_streams(s, cancelled=planning_cancelled)
                        self._persist(s)
                except PlaylistPending:
                    with self.lock:
                        if not s.halted:
                            s.error = None
                    self._persist(s)
                except PlaylistChanged as exc:
                    logger.warning("Radio saved-playlist conflict: playlist=%s current=%s reason=%s",
                                   s.playlist, s.observed_video, exc)
                    with self.lock:
                        s.error = str(exc)
                        if not s.stopped_by_user:
                            s.move(Phase.CONFLICT)
                        if s.seeded_launch:
                            s.exhausted = True
                        if s.seeded_launch or not s.playback_confirmed:
                            s.stop.set()
                    self._persist(s)
                except WorkClosing:
                    if self.work.accepting and not s.stop.is_set() and planning_cancelled():
                        continue
                    break
                except Exception as exc:
                    logger.warning("Radio Session maintenance failed", exc_info=True)
                    with self.lock:
                        s.error = str(exc)
        finally:
            with self.lock:
                s.stop.set()
                s.monitoring = False
                if s.phase == Phase.STOPPING:
                    s.move(Phase.STOPPED)
            if s.seeded_launch and s.local_id is None:
                self.launch.retain_seeded(s.playlist)
            try:
                self._persist(s)
            finally:
                if s.local_id is not None:
                    self.ctx.store.playlists.release_radio_launch(s.local_id)

    def advance(self, s):
        """Observe actual playback; append only to this session's saved playlist.

        Read back every addition. Keep an uncertain append pending so the next
        observation checks whether it landed before considering another write.
        """
        with self.operation:
            try:
                self._advance(s)
            finally:
                self._persist(s)

    def _advance(self, s, *, planning_cancelled=None):
        if s.stop.is_set() or planning_cancelled is not None and planning_cancelled():
            return
        if self._recover_playback(s):
            return
        if self.ctx.store.transient_radio_playlists and not self.ctx.store.activity_paused:
            if s.candidates.prepared is not None:
                s.candidates.prepared.retain(self.ctx.now_fn())
            self.launch.retain_provenance()
        if s.seeded_launch and not self._finish_seeded_launch(s, planning_cancelled):
            return
        player = self.listening.player(s)
        if player is None:
            if (s.playback_confirmed and s.directions and not any(s.directions.slots)
                    and self.listening.player(s, allow_paused=True)):
                self.listening.update(s, cancelled=planning_cancelled)
            return
        # Resolve an uncertain append before a switch or feedback replacement.
        if s.pending is not None:
            if not self._append(s):
                return
        # A resumed transaction may already have added the playing song remotely
        # while its last local mirror failed. Reconcile it before looking up position.
        if s.replacement:
            changed = self.listening.feedback(s)
            if changed and s.replacement.waiting is None:
                replacement = s.replacement
                view, history = s.candidate_view(), s.history_view()
                valid = [t for t in replacement.proposed[:LOOKAHEAD] if not self.policy.invalid(view, history, t)]
                replacement.proposed = self.policy.replenish(view, history, valid, replacement.slot,
                                                             excluded=replacement.excluded)
            if not self._finish_replacement(s):
                return
        if s.requested_direction:
            if not self._replan_selection(s, request=s.requested_direction):
                return
            if not self._finish_replacement(s):
                return
        player = self.listening.player(s)
        position = self.listening.record_queue_position(s, player)
        if position is None:
            return
        self.listening.feedback(s)
        if position < s.furthest:
            self.listening.update(s, cancelled=planning_cancelled)
            return
        scheduled = s.tracks[position + 1:]
        view, history = s.candidate_view(), s.history_view()
        invalid = [t for t in scheduled if self.policy.invalid(view, history, t)]
        if invalid:
            # A genre pin is temporary. Those songs become eligible again when
            # the DJ moves the dial or the currently playing genre changes.
            s.rejected.update(t["video_id"] for t in invalid if not self.policy.genre_mismatch(view, history, t))
            s.directions.blocked.update(s.rejected)
            valid = [t for t in scheduled if t not in invalid]
            excluded = s.directions.continuation_excluded
            proposal = self.policy.replenish(s.candidate_view(), history, valid, s.directions.active, excluded=excluded)
            s.edits.begin(RadioPlaylistTail(s.tracks, proposal, s.directions.active, excluded=excluded))
            if not self._finish_replacement(s):
                return
        self.listening.update(s, cancelled=planning_cancelled)
        # A bounded pass keeps Stop responsive even when someone skips rapidly.
        for _ in range(LOOKAHEAD + 1):
            player = self.listening.player(s)
            if s.stop.is_set() or player is None:
                return
            position = self.listening.record_queue_position(s, player)
            if position is None:
                return
            self.listening.update(s, cancelled=planning_cancelled)
            if len(s.tracks) - position - 1 >= LOOKAHEAD:
                s.error = None
                return
            if not self._append(s):
                return

    def _recover_playback(self, s):
        """Give Music time to repair its queue before navigating to a saved successor."""
        if (s.halted or s.requested_direction and s.requested_direction.get('play')
                or s.replacement and s.replacement.play):
            return False
        player = self.listening.player(s, allow_paused=True)
        if not player or not player.get('video_id'):
            return False
        error = player.get('error')
        if not error and not player.get('ended'):
            s.playback_recovery = None
            return False
        now = time.monotonic()
        with self.lock:
            intent = s.playback_intent
            if (s is not self.session or s.stop.is_set() or intent is None
                    or not self.ctx.bridge.playback_intent_current(intent)):
                return False
            position = self.listening.recovery_position(s, player)
            video = player['video_id']
            # A finished or failed native video can have no saved counterpart.
            # Continue this playlist from its confirmed played prefix in that case.
            after = s.furthest if position is None else position
            saved = s.tracks[position]['video_id'] if position is not None else None
            recovery = s.playback_recovery
            if recovery is not None and position is None:
                # A changed provider ID can be the result of the retry itself.
                # Keep the same retry window and guard navigation with its latest ID.
                recovery.video = video
            elif recovery is None or recovery.video != video:
                recovery = PlaybackRecovery(video, now + 4, successors=recovery.successors if recovery else set())
                s.playback_recovery = recovery
                s.refresh_needed = True
                logger.info("Radio recovery waiting for native queue: playlist=%s saved=%s current=%s "
                            "after_index=%s reason=%s", s.playlist, saved, video, after, error or "ended")
                return True
            if now < recovery.ready_at:
                return True
            retry = bool(error and not recovery.retried and self.listening.removed_current(s) is None)
            target = video if retry else next(
                (t['video_id'] for t in s.tracks[after + 1:] if t['video_id'] not in recovery.successors), None)
            if target:
                # Allow the extension's background navigation and playback retry
                # to settle. A later observation, rather than send, proves play.
                recovery.ready_at = now + 12
                try:
                    sent = self.playback.navigate(s.playlist, target, intent=intent, failed_video=video)
                except BridgeError as exc:
                    logger.info("Radio recovery navigation unconfirmed: playlist=%s target=%s", s.playlist, target)
                    sent = exc.outcome != 'not-dispatched'
                if sent:
                    if retry:
                        recovery.retried = True
                    else:
                        recovery.successors.add(target)
                    logger.info("Radio recovery %s: playlist=%s saved=%s current=%s after_index=%s target=%s reason=%s",
                                "retry" if retry else "skip", s.playlist, saved, video, after, target, error or "ended")
                return True
        if not s.exhausted and not s.replacement and not s.requested_direction:
            self._append(s)
        return True

    def _finish_seeded_launch(self, s, cancelled):
        # Once playing was observed, the same playlist can finish filling while paused.
        player = self.listening.player(s, allow_paused=True) if s.furthest >= 0 else None
        if player is None and (s.playback_confirmed or s.pending is not None or time.monotonic() < s.launch_deadline):
            return False
        if player is not None:
            # The heard seed is enough to plan. Publish the choices before
            # waiting on YouTube to confirm the next songs in the saved queue.
            if s.directions and not any(s.directions.slots):
                self.listening.update(s, cancelled=cancelled)
                streams = sum(bool(slot and slot['tracks']) for slot in s.directions.slots)
                if s.launch_id and streams:
                    logger.info('Radio launch timing: launch=%r stage=streams_planned at_ms=%d streams=%d',
                                s.launch_id, time.time_ns() // 1_000_000, streams)
            for _ in range(INITIAL_TRACKS - len(s.tracks)):
                if s.stop.is_set() or cancelled is not None and cancelled():
                    return False
                if not self._append(s):
                    break
            if s.pending is not None or (len(s.tracks) < INITIAL_TRACKS and not s.exhausted):
                return False
        self.launch.publish_seeded(s)
        self._persist(s)
        if s.launch_id is not None and self.persistence.revision and self.persistence.revision[0] == s.episode_id:
            self._take_seeded_recovery(s.launch_id)
        s.initial_readback = None
        s.seeded_launch = False
        if s.local_id is None:
            self.launch.retain_seeded(s.playlist)
        elif s.save_effects:
            self._record_launch_save(s)
        return True

    def _append(self, s):
        if s.pending is None:
            track = self.policy.next_track(s.candidate_view())
            if track is None:
                s.exhausted = True
                return False
            s.selected.append(track)
            s.edits.begin(AppendOperation(track))
        s.settle()
        self._persist(s)
        operation = s.edits.append
        result = self.mutations.append(self._target(s), s.edits, s.playlist_view(self.ctx.now_fn()))
        self._apply_mutation_result(s, result)
        if result.status == 'confirmed':
            with self.lock:
                s.edits.finish(operation)
                # A quick playback transition can append before the menu finishes filling.
                if not s.directions.filling:
                    s.directions.continuation_excluded.clear()
                s.exhausted = False
                s.error = None
                s.refresh_needed = True
                if s.seeded_launch:
                    s.initial_readback = result.snapshot
            self._persist(s)
            if not s.seeded_launch:
                self.listening.observe(s)
            return True
        if result.status in {'rejected', 'discarded'}:
            if result.rejected:
                self.listening.reject(s, result.rejected)
            s.edits.finish(operation)
            s.selected = list(s.tracks)
            s.error = None
            self._persist(s)
            return True
        return False
