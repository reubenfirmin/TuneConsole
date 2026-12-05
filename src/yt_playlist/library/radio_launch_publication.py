"""Publish a confirmed Radio destination, its Undo, and its first checkpoint."""
import json
import time
from dataclasses import dataclass

from yt_playlist.core import radio_checkpoint_policy as policy
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.library.playlist_metadata import GENERATED_DESCRIPTION, content_hash
from yt_playlist.repos.base import GENERATED_GROUP
from yt_playlist.util.music_catalog import source_fields


@dataclass(frozen=True)
class RadioLaunchPublication:
    params: str
    undo: str
    group: str
    local_id: int | None = None
    marker: str | None = None

    @classmethod
    def for_seeded(cls, title, account, playlist, post, *, local_id=None, marker=None):
        videos = post['videos']
        params = {'title': title, 'source': 'recommendations', 'group': GENERATED_GROUP,
                  'added': len(videos), 'skipped': 0, 'partial': False,
                  'added_handles': dict(zip(videos, post['handles'])),
                  'addition': {'confirmed': videos, 'rejected': [], 'uncertain': [], 'unattempted': []}}
        return cls(json.dumps(params), json.dumps({'new_ytm': playlist, 'target_identity': account, 'post': post}),
                   GENERATED_GROUP, local_id, marker)

    def save(self, store, checkpoints, encoded, *, expected, now):
        state = json.loads(encoded)
        account, remote = state['identity'], state['playlist']
        queue = policy.queue(state)
        videos = list(dict.fromkeys(track['video_id'] for track, _ in queue))
        proof = json.loads(self.undo)
        if (not videos or policy.operation(state) is not None
                or (remote, account, videos) != (proof['new_ytm'], proof['target_identity'], proof['post']['videos'])):
            raise ValueError('Initial Radio publication requires a confirmed starting queue')
        entries = checkpoints.repository.launch_entries(videos)
        for track, _ in queue:
            if track['video_id'] not in entries:
                store.tracks.upsert_track(
                    track['video_id'], track.get('title') or '', track.get('artist') or '',
                    **source_fields(track), thumbnail=track.get('thumbnail'))
        return self._publish(store, checkpoints, state, proof, queue, videos, expected=expected, now=now)

    @finalizer
    def _publish(self, store, checkpoints, state, proof, queue, videos, *, expected, now):
        owner, account, remote = state['episode_id'], state['identity'], state['playlist']
        actions = store.actions
        repo = checkpoints.repository
        with actions.files.retained(), checkpoints.files.retained():
            integrity = checkpoints.files.describe('radio-session', owner, state)
            with atomic_write(store):
                action = actions.reserve_radio_copy(self.params, self.undo, now)
                file_id = repo.reserve_file(owner, integrity)
            action = actions.write_radio_copy(action)
            reference = checkpoints.files.publish_reserved(file_id, 'radio-session', owner, state, expected=integrity)
            with atomic_write(store):
                entries = repo.launch_entries(videos)
                rows = [(position, *entries[track['video_id']][:2], track['video_id'], status)
                        for position, (track, status) in enumerate(queue)]
                keys = {entries[video][2] for video in videos}
                thumbnail = next((track['thumbnail'] for track, _ in queue if track.get('thumbnail')), None)
                if self.local_id is None:
                    pid, scope = store.playlists.repository.publish_radio_destination(
                        account, remote, state['title'], self.group, videos, content_hash(keys), thumbnail,
                        proof['post'].get('description') or GENERATED_DESCRIPTION, now)
                else:
                    pid, scope = store.playlists.repository.attach_radio_launch(
                        self.local_id, account, remote, self.group, self.marker, proof['post'], now)
                repo.remember_scope(scope)
                actions.repository.publish_radio_copy(action, scope=scope, account=account, remote=remote)
                revision = repo.publish(state, state['phase'], expected[1] + 1 if expected else 1,
                    reference, rows, None,
                    file_id=file_id, expected=expected, now=time.time(), new_scope=scope)
        return pid, revision
