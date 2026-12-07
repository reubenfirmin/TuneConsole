"""Continue First Sounds through ordinary saved recording occurrences.

Explicit playback/continuation actions request saved successors. YouTube
observations describe presentation and listening history; they never start
preparation, confirm queue execution or schedule a retry here.
"""
import logging
import threading
from uuid import uuid4

from yt_playlist.core.music_api_contract import TrackSelection
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.library.music_api_composition import music_api
from yt_playlist.rec import onboarding
from yt_playlist.rec.radio_startup import eligible_seeds
from yt_playlist.repos.music_api import MusicAPIRepo
from yt_playlist.util.version_policy import VersionSelection

LOOKAHEAD = 3
log = logging.getLogger(__name__)


class FirstSounds:
    def __init__(self, ctx):
        self.ctx = ctx
        self.operation = threading.Lock()
        self.state = ctx.store.radio_checkpoints.first_sounds()

    def begin(self, result):
        """Retain the ordinary playlist created by the user's explicit action."""
        if not result.get('pid') or not result.get('added'):
            return
        with self.operation:
            playlist = self.ctx.store.playlists.get_playlist(result['pid'])
            tracks = [{**track, 'key': track['identity_key']}
                      for track in self.ctx.store.charts.playlist_tracks_detail(result['pid'])]
            self.state = dict(episode_id=uuid4().hex, playlist=result.get('new_ytm'),
                local_id=result['pid'], identity=playlist.account_id, title=playlist.title,
                tracks=tracks, stopped=False)
            self.ctx.store.radio_checkpoints.save_first_sounds(self.state, new=True)

    def extend(self, playlist_id, occurrence):
        """Keep three saved successors ahead of an explicitly requested slot."""
        try:
            self._extend(playlist_id, occurrence)
        except Exception:
            # Preserve useful committed work. A later explicit continuation
            # reads saved occurrences again; no playback receipt is needed.
            log.info('First sounds continuation deferred', exc_info=True)

    def played(self, playlist_id, occurrence):
        """Schedule continuation from an explicit app queue selection."""
        with self.operation:
            if (not self.state or self.state.get('stopped') or self.state['local_id'] != playlist_id
                    or type(playlist_id) is not int or type(occurrence) is not int
                    or playlist_id <= 0 or occurrence <= 0):
                return False
        self.ctx.work.schedule(f'First Sounds continuation {playlist_id}',
                               lambda: self.ctx.work.run_worker('first_sounds', self.extend,
                                                                playlist_id, occurrence))
        return True

    def _extend(self, playlist_id, occurrence):
        with self.operation:
            state = self.state
            if (not state or state.get('stopped') or state['local_id'] != playlist_id
                    or self.ctx.store.activity_paused):
                return
        # Selection uses a worker reader. Never hold the session lock while a
        # writer finalizer may need it, or calculate on the frontend FIFO.
        playlist = self.ctx.store.playlists.device_playlist(playlist_id)
        if playlist is None:
            return
        saved = playlist['entries']
        position = next((i for i, track in enumerate(saved) if track['id'] == occurrence), None)
        if position is None:
            return
        needed = LOOKAHEAD - (len(saved) - position - 1)
        if needed <= 0:
            return
        candidates = self._candidates()
        api = music_api(self.ctx)
        with self.ctx.store.read_view() as reader:
            policy = reader.tracks.version_policy(
                destination=[track['identity_key'] for track in saved])
            sources = MusicAPIRepo(reader).sources_for({track['recording_id'] for track in candidates})
            versions = VersionSelection(policy)
            present = {track['recording_id'] for track in saved}
            added = []
            for track in candidates:
                recording = track['recording_id']
                if recording in present or not versions.permits(track['key']):
                    continue
                try:
                    row, source, entry = api.select(TrackSelection(track_id=recording),
                                                   sources=sources.get(recording, ()))
                except ValueError:
                    continue
                versions.take(row['identity_key'])
                added.append(api.playlist_entry(row, entry))
                present.add(recording)
                if len(added) >= needed:
                    break
        if added:
            work = getattr(self.ctx, 'work', None)
            if work is None or work.coordinator.current:
                published = self._append(state, playlist, added, policy['membership_revision'])
            else:
                from yt_playlist.core.db_context import release_request_read
                published = work.command(
                    self._append, state, playlist, added, policy['membership_revision'])
                if published:
                    release_request_read()
            if published:
                # Ordinary queue publication is independent of sensor delivery.
                jobs = getattr(self.ctx, 'background_jobs', None)
                if jobs is not None:
                    jobs.changed(playlist_id)

    @finalizer
    def _append(self, state, playlist, added, membership_revision):
        with self.operation:
            if self.state is not state or state.get('stopped') or self.ctx.store.activity_paused:
                return False
            self.ctx.store.playlists.edit_device_playlist(playlist['id'], playlist['content_hash'], 'append',
                added=added, membership_revision=membership_revision)
            return True

    def _candidates(self):
        store = self.ctx.store
        tracks = onboarding.library_sample(store, n=64)
        return eligible_seeds(store, tracks, self.ctx.now_fn())
