"""Radio admission and complete launch/tuning commands, independent of HTTP."""
from contextlib import contextmanager
from copy import deepcopy

from yt_playlist.core.activity import cancellable_work, WorkClosing
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.rec import access, radio_tuning


class RadioCommands:
    def __init__(self, radio, player, settings, *, completed, require, logger,
                 requested_playback=None):
        self.radio, self.player, self.settings = radio, player, settings
        self.completed, self.require, self.logger = completed, require, logger
        self.requested_playback = requested_playback

    @contextmanager
    def admit_start(self, data):
        # Admission runs at request arrival, before the command enters a worker.
        # It preserves stop/start ordering even when worker scheduling reverses.
        with self.radio.launch_request(data.get('launch_id')) as launch:
            launch.trace = bool(launch.launch_id and type(data.get('clicked_at_ms')) is int)
            new_start = not launch.replay and not self.radio.seed_menu_is_stale(data.get('menu_id'))
            intent = None
            if new_start and not launch.cancelled.is_set():
                requested = None
                if data.get('seed_playback_id') and self.requested_playback is not None:
                    requested = self.requested_playback(data['seed_playback_id'],
                                                       self.player.current_playback_intent())
                # Preparation belongs to the already dispatched seed. Reusing
                # that explicit app intent preserves its source/token without
                # consulting provider output or waiting for its HTTP receipt.
                intent = requested.intent if requested is not None else self.player.begin_playback_intent()
            yield intent, launch

    def start(self, data, intent, launch):
        owns_result = not launch.replay
        try:
            result = self._start(data, intent, launch)
        except BaseException as exc:
            if owns_result:
                with self.radio.lock:
                    # Keep diagnostics internal. A lost HTTP response is
                    # reconciled against this job, never by replaying audio.
                    launch.error = type(exc).__name__
            raise
        if owns_result:
            # Background stream publication can update live metadata after
            # this response. Recovery returns this launch's completed result.
            snapshot = deepcopy(result)
            with self.radio.lock:
                launch.result = snapshot
        return result

    def _start(self, data, intent, launch):
        if launch.replay:
            return self.radio.replay_start(launch)
        cancelled = launch.cancelled
        try:
            with cancellable_work(cancelled.is_set):
                if cancelled.is_set():
                    raise WorkClosing('Radio launch stopped')
                if self.radio.seed_menu_is_stale(data.get('menu_id')):
                    return {'ok': False, 'refresh_seeds': True}
                self._require_start(data)
        except WorkClosing:
            return {'ok': False, 'reason': 'Stopped during start.'}
        return self.radio.start(data.get('video_id'), data.get('local_date'), data.get('menu_id'),
            recording_key=data.get('recording_key'), playlist_id=data.get('playlist_id'), intent=intent, launch=launch,
            seed_playback_id=data.get('seed_playback_id'), seed_playlist_id=data.get('seed_playlist_id'))

    def seed(self, data):
        """Resolve audio for one-way dispatch, independently of launch preparation.

        Neither this command nor session creation waits for a playing report.
        Now-playing delivery updates presentation; it cannot complete a launch
        or trigger recommendation/playlist preparation.
        """
        if self.radio.seed_menu_is_stale(data.get('menu_id')):
            return {'ok': False, 'refresh_seeds': True}
        self._require_start(data)
        key = data.get('recording_key')
        if not key and not data.get('video_id'):
            tracks = self.radio.seeds()['tracks']
            if not tracks:
                raise ValueError('Choose a currently playable On Air song.')
            key = tracks[0]['key']
        entry = self.radio.recordings.seed_entry(key, video_id=data.get('video_id'),
                                                 menu_id=data.get('menu_id'))
        # The seed plays from its own one-song playlist. Saving it and the one
        # bounded YouTube create happen before this reply so the first
        # navigation carries the playlist; nothing waits afterward.
        saved = self.radio.seed_playlist(key, video_id=data.get('video_id'), menu_id=data.get('menu_id'))
        entry = {**entry, 'playlistId': saved['playlist_id'], 'occurrenceId': saved['occurrence_id']}
        return {'ok': True, 'entry': entry, 'seed_playlist_id': saved['playlist_id']}

    def _require_start(self, data):
        with work_span('radio: launch access', announce=True):
            if not self.radio.active and not self._starter(data):
                self.require('radio')

    def _starter(self, data):
        selected = data.get('recording_key') or data.get('video_id')
        return (data.get('playlist_id') is None and selected and data.get('menu_id')
                and not self.completed() and self.settings.get_setting('onboard_listening_format') == 'radio'
                and self.radio.starter_seed(data['menu_id'], selected,
                                            automatic=not bool(data.get('seed_playback_id'))))

    def admit_tuning(self, data):
        values = radio_tuning.controls(data)
        return values, self.radio.reserve_tuning()

    def tune(self, values, serial):
        try:
            if values['energy'] != .5:
                self.require('vibes')
        except access.AccessDenied:
            self.logger.info('Radio tuning refused: reason=energy_locked values=%s', values)
            return {'ok': False, 'tune_reason': 'energy_locked'}
        self.logger.info('Radio tuning admitted: values=%s', values)
        return self.radio.tune(values, serial=serial)

    def admit_select(self, video_id):
        # /radio/select commits the choice before the browser dispatches /play.
        # Bumping playback_intent here would poison s.playback_intent on stale
        # selections before /play ever runs; /play + bind_playback own the bump.
        return self.radio.reserve_action(), None
