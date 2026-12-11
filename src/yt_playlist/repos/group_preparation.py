"""Prepared Library inputs for live group grooming."""
from yt_playlist.repos import prepared_inputs
from yt_playlist.repos.recording_library import RECORDINGS_SQL
from .base import Repo, synchronized


class GroupPreparationRepo(Repo):
    @synchronized
    def corpus(self):
        # Neighbor retrieval needs the whole comparison population even when
        # only a small slice is being groomed. Read it once, without decoding
        # recording profiles that grooming reconstructs from source evidence.
        rows = self.conn.execute(f'''SELECT l.identity_key,p.*
            FROM ({RECORDINGS_SQL}) l
            JOIN prepared_recording_inputs p ON p.recording_id=l.recording_id
            ORDER BY l.identity_key''').fetchall()
        return [(r['identity_key'], prepared_inputs.payload(r)) for r in rows]
