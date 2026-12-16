"""Recording aliases and their stored references, without document I/O."""
from yt_playlist.repos import album_tracklists
from yt_playlist.repos import recording_library, recommendation_invalidation
from yt_playlist.repos import mood
from yt_playlist.repos import recommendation_impressions
from yt_playlist.repos import feedback_writes
from yt_playlist.repos.catalog_keys import resolve_recording
from yt_playlist.repos.base import Repo, synchronized, snapshot_read, lookup_read


class RecordingKeysRepo(Repo):
    @synchronized
    def add_alias(self, alias, recording, source):
        with self.conn.atomic(join=True):
            self.conn.execute('INSERT OR IGNORE INTO recording_aliases VALUES (?,?,?)', (alias, recording, source))
        return [dict(row) for row in self.conn.execute('SELECT r.id,r.identity_key,r.artist FROM recording_aliases a '
            'JOIN recordings r ON r.id=a.recording_id WHERE a.alias=?', (alias,))]

    @snapshot_read
    def rekey_inputs(self, recording):
        return {'feedback': [dict(row) for row in self.conn.execute(
            'SELECT rowid,* FROM rec_feedback WHERE recording_id=?', (recording,))]}

    @synchronized
    def apply_rekey(self, old_key, new_key, recording, feedback, *, previous=None, association=None):
        subject = recording if previous is None else previous
        with self.conn.atomic(join=True):
            album_tracklists.reassociate(self.conn, subject, recording)
            self.conn.execute('UPDATE rec_served_impressions SET identity_key=?,recording_id=? WHERE recording_id=?',
                              (new_key, recording, subject))
            for table in ('play_events', 'listening_observations'):
                self.conn.execute(f'UPDATE main.{table} SET recording_id=?,unresolved_subject_key=NULL '
                                  'WHERE recording_id=?', (recording, subject))
            if previous is not None:
                feedback_writes.delete(self.conn, 'recording_id=?', (previous,))
                mood.move_recording(self.conn, previous, recording)
            for row in feedback:
                feedback_writes.delete(self.conn, 'rowid=?', (row['rowid'],))
                feedback_writes.write(self.conn, dict(surface=row['surface'], item_key=new_key, kind=row['kind'],
                    reason=row['reason'], scope=row['scope'], until=row['until'], created_at=row['created_at'],
                    target_type=row['target_type'], recording_id=recording), age='newer')
            recommendation_impressions.rekey(self.conn, old_key, new_key)
            if previous is None:
                self.conn.execute('UPDATE recordings SET identity_key=? WHERE id=?', (new_key, recording))
                if old_key != new_key:
                    from yt_playlist.repos import content_work
                    content_work.enqueue(self.conn, [k for k in (old_key, new_key) if k is not None])
            from yt_playlist.repos.association_work import complete
            complete(self.conn, association, 'keys')
            recording_library.refresh(self.conn, (subject, recording), keys=(old_key, new_key))
            recommendation_invalidation.queue_refresh(self.conn)

    @lookup_read
    def key_candidates(self, key):
        direct = self.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key,)).fetchone()
        return {'direct': resolve_recording(self.conn, direct[0]) if direct else None,
                'aliases': {resolve_recording(self.conn, row[0]) for row in self.conn.execute(
                    'SELECT recording_id FROM recording_aliases WHERE alias=?', (key,))}}

    @synchronized
    def resolve_mood_seeds(self, key, recording, reason):
        with self.conn.atomic(join=True):
            mood.resolve_key(self.conn, key, recording, reason)

    @lookup_read
    def listening_keys(self, recording):
        return [row[0] for row in self.conn.execute('SELECT alias FROM recording_aliases WHERE recording_id=? '
            'UNION SELECT identity_key FROM recordings WHERE id=?', (recording, recording))]

    @synchronized
    def resolve_listening_keys(self, recording, keys):
        keys = tuple(keys)
        changed = False
        with self.conn.atomic(join=True):
            previous = []
            for key in keys:
                for table in ('play_events', 'listening_observations'):
                    exact = " AND NULLIF(trim(video_id),'') IS NULL" if table == 'play_events' else ''
                    previous.extend(self.conn.execute(f'SELECT recording_id,unresolved_subject_key FROM {table} '
                        f'WHERE recording_id IS NULL AND raw_identity_key=?{exact}', (key,)).fetchall())
                    result = self.conn.execute(f'UPDATE main.{table} SET recording_id=?,unresolved_subject_key=NULL '
                        f'WHERE recording_id IS NULL AND raw_identity_key=?{exact}', (recording, key))
                    changed = changed or result.rowcount > 0
            if changed:
                recording_library.refresh_listening(self.conn, [*previous, (recording, None)], keys=keys)
                recommendation_invalidation.queue_refresh(self.conn)
        return changed

    @synchronized
    def invalidate_catalog(self):
        from yt_playlist.repos import recommendation_invalidation
        with self.conn.atomic(join=True):
            recommendation_invalidation.catalog_changed(self.conn)
