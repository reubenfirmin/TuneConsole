"""Prepare On Air streams and maintain the saved recording window."""
from contextlib import nullcontext
import inspect

from yt_playlist.core.activity import WorkClosing, cancellable_work
from yt_playlist.core.music_api_contract import TrackSelection
from yt_playlist.core.worker_coordinator import BACKGROUND, finalizer
from yt_playlist.rec.radio_restored import RestoredCandidates
from yt_playlist.web.radio_direction_jobs import RadioDirectionJobs


class RadioQueue:
    def __init__(self, work, listening, recordings, operation, *, current, persist, notify, deliver):
        self.work, self.recordings = work, recordings
        self.operation, self.lock = operation, listening.lock
        self.policy = listening.policy
        self.current, self.persist, self.notify, self.deliver = current, persist, notify, deliver
        try:
            self._notify_accepts_playback = 'playback' in inspect.signature(notify).parameters
        except (TypeError, ValueError):
            self._notify_accepts_playback = False
        self.directions = RadioDirectionJobs(work, listening, current, self._published, notify=notify)
        # Presence means a fill is admitted. True requests one more pass.
        self._fills = {}

    def filling(self, s):
        with self.lock:
            return id(s) in self._fills

    def cancel(self, s):
        with self.lock:
            self.directions.cancel(s)
            self._fills.pop(id(s), None)
            self.work.coordinator.cancel(f'radio-fill-{id(s)}')

    @staticmethod
    def _launch_window_filled(s):
        tracks = getattr(s, 'tracks', None)
        if tracks is None:
            return True
        return len(tracks) >= max(0, getattr(s, 'position', 0)) + 3

    def prepare(self, s):
        with self.lock:
            if s.stop.is_set() or not self.current(s) or not self.work.accepting:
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
            self.directions.request(s, defer_replacements=True)
            return
        self.directions.request(s)
        self.schedule_fill(s)

    def _published(self, s, slot):
        """Checkpoint active or final stream publication to avoid per-slot write amplification."""
        with self.lock:
            if not self.current(s) or s.stop.is_set():
                return
            is_active = bool(s.directions and slot == s.directions.active)
            should_persist = is_active or not s.directions_pending
            filled = self._launch_window_filled(s)
        try:
            if should_persist:
                self.persist(s)
        finally:
            if is_active:
                if filled:
                    self.directions.release_replacements(s)
                self.schedule_fill(s)
            self.notify()

    def schedule_fill(self, s):
        with self.lock:
            if (not self.current(s) or s.stop.is_set() or not self.work.accepting
                    or self.directions.active_replacing(s)):
                return
            key = id(s)
            if key in self._fills:
                self._fills[key] = True
                return
            self._fills[key] = False
        try:
            self.work.schedule(f'radio-fill-{id(s)}', lambda: self._refill(s),
                               priority=BACKGROUND, parallel=True)
        except BaseException as exc:
            with self.lock:
                self._fills.pop(key, None)
            if isinstance(exc, WorkClosing) or (isinstance(exc, RuntimeError) and not self.work.accepting):
                return
            raise

    def _refill(self, s):
        """Save current plus two without waiting for alternative streams."""
        cancelled = lambda: (not self.current(s) or s.stop.is_set()
                             or not self.work.accepting or self.directions.active_replacing(s))
        try:
            if cancelled():
                return
            with self.work.worker_run('radio_queue_refill'), cancellable_work(cancelled):
                if self.fill_forward(s, max(0, s.position)) and not cancelled():
                    self.persist(s)
                    if self._notify_accepts_playback:
                        self.notify(playback=True)
                    else:
                        self.notify()
        finally:
            with self.lock:
                again = self._fills.pop(id(s), False)
            if again and not cancelled():
                self.schedule_fill(s)
            elif not cancelled():
                # Release deferred Streams 2-4 even after a partial 1-track fill,
                # zero-track fill, or transient fill/persist error.
                self.directions.release_replacements(s)

    def selected(self, s):
        """Publish the chosen head now and leave ranking to the reader."""
        self.dispatch(s)
        self.prepare(s)

    def dispatch(self, s):
        """Schedule queue composition after a short saved-playlist finalizer.

        An explicit selection can call this while holding the writer.
        Source resolution belongs on a reader; no provider or browser reply
        can keep the frontend queue occupied here.
        """
        with self.lock:
            if not self.current(s) or s.stop.is_set() or not self.work.accepting:
                return
            filled = self._launch_window_filled(s)
        self.deliver(s)
        # Release deferred Streams 2-4 only once the initial 2-track window
        # is saved and YouTube publish is scheduled ahead of/parallel to them.
        if filled:
            self.directions.release_replacements(s)
        # Appending changes which preview recordings are already scheduled.
        # Route this ordinary event back through preparation; no timer or
        # track-count detector is needed to discover consumed previews.
        self.directions.request(s, defer_replacements=not filled)

    def fill_forward(self, s, position):
        """Keep current plus two, using the ordinary picker one song at a time.

        This is a recording window, independent of audio storage. YouTube gets
        its exact projection; local-only songs keep their place in the app queue.
        Committing a successor never marks it heard or expires the active stream.
        """
        # Failed sources still occupy saved positions without advancing heard history.
        position = max(position, max((i for i, t in enumerate(s.tracks) if t.get('unplayed')), default=position))
        saved_count = len(s.tracks)
        if saved_count >= position + 3:
            return False

        model = s.candidates.planning_model() if isinstance(s.candidates, RestoredCandidates) else s.candidates
        prepared = getattr(model, 'prepared', None)
        # Successive picks share catalog facts, not rankings. Each pick sees the
        # preceding saved recording, and every append retains its revision check.
        appended = False
        try:
            with prepared.planning_read() if prepared is not None else nullcontext():
                query = getattr(model, 'version_policy', None)
                versions = query() if callable(query) else self.recordings.store.tracks.version_policy()
                while len(s.tracks) < position + 3:
                    with self.operation, self.lock:
                        previous = self._selection_state(s)
                        view = s.candidate_view()
                    # Selection can be slow. Never hold Radio's foreground lock or
                    # the writer while computing it. Publish only this prepared
                    # recording, rechecking the actual session before appending.
                    track = self.policy.next_track(view)
                    if track is None:
                        break
                    if not self._append_prepared(s, track, previous, versions):
                        break
                    appended = True
        finally:
            if appended and not s.stop.is_set():
                self.dispatch(s)
        return len(s.tracks) > saved_count

    @staticmethod
    def _selection_state(s):
        active = s.directions.active if s.directions else None
        branch = s.directions.slots[active] if active is not None else None
        # Advancing the sounding occurrence or replacing another stream does
        # not invalidate a useful choice for this same saved tail. An explicit
        # stream/source change still changes this concrete selection identity.
        return (tuple(track['key'] for track in s.tracks), s.candidates,
                active, branch['id'] if branch else None)

    @finalizer
    def _append_prepared(self, s, track, previous, versions):
        with self.operation, self.lock:
            if not self.current(s) or s.stop.is_set() or self._selection_state(s) != previous:
                return False
            replay = bool(track.get('_radio_replay'))
            result = self.recordings.music().add_recording(
                s.local_id, TrackSelection(track_id=track['recording_id']),
                allow_version_conflict=replay, allow_duplicate=replay, version_policy=versions)
            if not result['added']:
                self.recordings.reconcile(s)
                return False
            s.tracks.append(track)
            return True
