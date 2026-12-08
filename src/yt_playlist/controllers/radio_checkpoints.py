"""Order Radio catalog admission, checkpoint files and SQL publication."""
from contextlib import contextmanager
import json
import time

from yt_playlist.core import radio_checkpoint, radio_checkpoint_policy as policy
from yt_playlist.core.worker_coordinator import finalizer

ORIGIN_KEYS = ('radio_session_playlist_ids', 'radio_playlist_ytm', 'radio_playlist_a_ytm', 'radio_playlist_b_ytm')


class RadioCheckpoints:
    def __init__(self, repository, tracks, files, guard):
        self.repository, self.tracks = repository, tracks
        self.files, self.guard = files, guard

    def protected_app_mirrors(self):
        return self.repository.protected_app_mirrors()

    def launch_receipts(self):
        return self.repository.launch_receipts()

    def first_sounds(self):
        return self.repository.first_sounds()

    @finalizer
    def save_first_sounds(self, state, *, new=False):
        self.repository.save_first_sounds(state, new=new)

    @finalizer
    def reserve_launch(self, launch_id, episode):
        return self.repository.reserve_launch(launch_id, episode)

    def load(self):
        with self.files.retained():
            facts = self.repository.checkpoint_facts()
            header = facts['header']
            if header is None:
                return None, None
            state = self.files.read(self._reference(header), kind='radio-session', owner=header['id'])
            policy.project_queue(state, header, facts['queue'])
            if state.get('local_id') is None and header.get('local_playlist_id') is not None:
                state['local_id'] = header['local_playlist_id']
            revision = (header['id'], header['revision'])
            return state, revision

    @contextmanager
    def native_upgrade_transaction(self):
        with self.guard(), self.repository.conn.atomic():
            yield

    def resolve_track_source(self, recording_id, video_id):
        return self.repository.resolve_track_source(recording_id, video_id)

    @finalizer
    def upgrade_native(self, encoded, *, expected):
        """Cut over one selected native checkpoint; ordinary saves cannot reassign it.

        The caller has imported or reused its ordinary app playlist. Repoint
        the same episode and publish its complete replacement checkpoint in
        one transaction. Original saved provider playlists remain untouched.
        This is an upgrade boundary, never an alternate session runtime.
        """
        state = json.loads(encoded)
        if state.get('app_owned') is not True or state.get('identity') is not None:
            raise ValueError('Radio upgrade requires an ordinary app session')
        with self.guard(), self.repository.conn.atomic(join=True):
            self.repository.upgrade_native_owner(state['episode_id'], state['local_id'], expected=expected)
            return self.save(encoded, expected=expected)

    @finalizer
    def save(self, encoded, *, expected):
        with self.guard(), self.files.retained():
            state = json.loads(encoded)
            owner, account = state.get('episode_id'), state.get('identity')
            facts = self.repository.save_facts(owner if isinstance(owner, str) else None)
            head = facts['head']
            observed = (head['id'], head['revision']) if head else None
            if observed != expected:
                raise ValueError('Radio session changed in another worker; reload its checkpoint')
            if not isinstance(owner, str) or not owner:
                raise ValueError('Radio checkpoint requires an episode ID')
            if state.get('app_owned') is not True or account is not None or type(state.get('local_id')) is not int:
                raise ValueError('Radio checkpoint requires its app playlist')
            existing = facts['existing']
            if existing and (existing['account_id'] != account or not head or head['id'] != owner):
                raise ValueError('Radio episode identity cannot be reassigned or resurrected')
            revision = existing['revision'] + 1 if existing else 1
            phase = radio_checkpoint.normalize(state)['phase']
            queue = policy.queue(state)
            # Metadata reconciliation can change a title/artist key while
            # this session is playing. Its saved recording IDs stay valid.
            rows = [(position, track['recording_id'], None, None, status)
                    for position, (track, status) in enumerate(queue)]
            integrity = self.files.describe('radio-session', owner, state)
            file_id = self.repository.reserve_file(owner, integrity)
            reference = self.files.publish_reserved(file_id, 'radio-session', owner, state, expected=integrity)
            return self.repository.publish(state, phase, revision, reference, rows,
                                           file_id=file_id, expected=expected, now=time.time())

    @finalizer
    def remember_playlists(self, playlists, account=None):
        playlists = list(playlists)
        if any(not isinstance(value, str) or not value for value in playlists):
            raise ValueError('Radio origin requires a provider playlist ID')
        with self.guard():
            self.repository.remember_playlists(playlists, account)

    def playlist_ids(self):
        return self.repository.playlist_ids()

    @staticmethod
    def _reference(header):
        return tuple(header[key] for key in ('recovery_filename', 'recovery_digest', 'recovery_bytes'))
