"""Command definitions in files and existing entity reads for script input."""
from yt_playlist.repos.catalog_query import LIBRARY_RECORDINGS_SQL
from yt_playlist.repos.base import Repo, snapshot_read
from yt_playlist.repos.base import synchronized
from yt_playlist.repos.state_document_files import COMMANDS


class CommandsRepo(Repo):
    @snapshot_read
    def definitions(self):
        return COMMANDS.read(self.conn, 'definitions') or []

    @synchronized
    def save_definitions(self, definitions):
        with self.conn.atomic():
            COMMANDS.write(self.conn, 'definitions', definitions)

    @snapshot_read
    def already_liked(self, recording_id):
        return self.conn.execute('''SELECT 1 FROM recordings r JOIN rec_feedback f
            ON f.item_key=r.identity_key WHERE r.id=? AND f.kind='like' AND f.scope=''
            LIMIT 1''', (recording_id,)).fetchone() is not None

    @snapshot_read
    def resolve(self, event):
        recording = event.get('recording_id')
        if recording is not None:
            row = self.conn.execute('SELECT id FROM recordings WHERE id=? AND redirect_recording_id IS NULL',
                                    (recording,)).fetchone()
        else:
            row = self.conn.execute('''SELECT r.id FROM track_sources s JOIN recordings r ON r.id=s.recording_id
                WHERE (s.video_id=? OR (s.source_type='local' AND s.local_id=?))
                  AND r.redirect_recording_id IS NULL ORDER BY s.id LIMIT 1''',
                (event.get('video_id'), event.get('local_id'))).fetchone()
        return row[0] if row else None

    @snapshot_read
    def playlist(self, identity):
        row = self.conn.execute('''SELECT p.id,p.title,p.device_generated,s.origin FROM playlists p
            LEFT JOIN playlist_scopes s ON s.id=p.playlist_scope_id WHERE p.id=? AND p.is_current=1''',
                                (identity,)).fetchone()
        if row is None:
            return None
        entries = [dict(entry) for entry in self.conn.execute('''SELECT i.id,i.position,
            COALESCE(i.recording_id,s.recording_id) recording_id,s.id source_id,s.video_id,s.source_ref,
            r.title,r.artist FROM playlist_items i
            JOIN track_sources s ON s.id=i.track_source_id
            LEFT JOIN recordings r ON r.id=COALESCE(i.recording_id,s.recording_id)
            WHERE i.playlist_id=? ORDER BY i.position,i.id''', (identity,))]
        return {**dict(row), 'entries': entries}

    @snapshot_read
    def memberships(self):
        result = {}
        for recording, group in self.conn.execute(f'''SELECT m.recording_id,m.group_id
            FROM ({LIBRARY_RECORDINGS_SQL}) l JOIN group_members m ON m.recording_id=l.recording_id
            WHERE m.group_id IS NOT NULL'''):
            result.setdefault(recording, set()).add(group)
        return result
