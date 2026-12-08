"""SQL checkpoint owners, queue references and revision admission for Radio."""
import json

from yt_playlist.repos import radio_provenance, radio_storage
from yt_playlist.core.db_revisions import setting_reads
from yt_playlist.repos.base import Repo, lookup_read, snapshot_read, synchronized
from yt_playlist.repos import collection_file_writes


class RadioCheckpointRepo(Repo):
    @snapshot_read
    def protected_app_mirrors(self):
        """Keep an active Radio episode's mirror even before it resumes in memory."""
        return {row[0] for row in self.conn.execute('''
            SELECT DISTINCT COALESCE(p.provider_playlist_id,p.playlist_scope_id)
            FROM radio_sessions s
            JOIN playlist_scopes scope ON scope.id=s.playlist_scope_id AND scope.kind='app'
            JOIN active_playlists p ON p.playlist_scope_id=scope.id
            WHERE s.selected=1 AND s.status NOT IN ('stopping','stopped')
        ''')}

    @lookup_read
    def first_sounds(self):
        row = self.conn.execute('SELECT first_sounds FROM radio_sessions WHERE first_sounds IS NOT NULL').fetchone()
        return json.loads(row[0]) if row else None

    @synchronized
    def save_first_sounds(self, value, *, new=False):
        episode = value['episode_id']
        encoded = json.dumps(value, sort_keys=True)
        with self.conn.atomic():
            if new:
                self.conn.execute('DELETE FROM radio_sessions WHERE first_sounds IS NOT NULL AND id<>?', (episode,))
                self.conn.execute("INSERT INTO radio_sessions(id,status,first_sounds) VALUES (?,'reserved',?)",
                                  (episode, encoded))
            else:
                changed = self.conn.execute('UPDATE radio_sessions SET first_sounds=? WHERE id=? AND first_sounds IS NOT NULL',
                                            (encoded, episode)).rowcount
                if changed != 1:
                    raise ValueError('First sounds checkpoint no longer owns playback')

    @lookup_read
    def launch_receipts(self):
        return dict(self.conn.execute('SELECT launch.value,s.id FROM radio_sessions s,json_each(s.launch_ids) launch'))

    def _record_launch(self, launch_id, episode):
        return self.conn.execute("""
            INSERT INTO radio_sessions(id,status,launch_ids)
            SELECT ?,'reserved',json_array(?) WHERE NOT EXISTS (
                SELECT 1 FROM radio_sessions s,json_each(s.launch_ids) launch WHERE launch.value=?
            )
            ON CONFLICT(id) DO UPDATE SET launch_ids=json_insert(launch_ids,'$[#]',?)
        """, (episode, launch_id, launch_id, launch_id)).rowcount == 1

    @synchronized
    def reserve_launch(self, launch_id, episode):
        """Record ownership before playlist creation."""
        with self.conn.atomic():
            return launch_id is None or self._record_launch(launch_id, episode)

    @lookup_read
    def resolve_track_source(self, recording_id, video_id):
        row = self.conn.execute('''
            SELECT id,recording_id FROM track_sources WHERE recording_id=?
            ORDER BY CASE WHEN video_id=? THEN 0 ELSE 1 END,id LIMIT 1
        ''', (recording_id, video_id)).fetchone()
        return dict(row) if row is not None else None

    @synchronized
    def upgrade_native_owner(self, owner, playlist_id, *, expected):
        """Upgrade the exact selected native owner inside its checkpoint transaction."""
        if not self.conn.in_transaction:
            raise RuntimeError('Radio checkpoint upgrade requires a transaction')
        head = self.conn.execute(radio_storage.SELECTED_REVISION).fetchone()
        if (tuple(head) if head else None) != expected or not head or head['id'] != owner:
            raise ValueError('Radio session changed before its checkpoint upgrade')
        target = self.conn.execute('''
            SELECT p.playlist_scope_id FROM active_playlists p
            JOIN playlist_scopes scope ON scope.id=p.playlist_scope_id AND scope.kind='app'
            WHERE p.id=?
        ''', (playlist_id,)).fetchone()
        if target is None:
            raise ValueError('Radio checkpoint upgrade requires its app playlist')
        changed = self.conn.execute('''
            UPDATE radio_sessions SET account_id=NULL,playlist_scope_id=?
            WHERE id=? AND selected=1 AND account_id IS NOT NULL AND revision=?
        ''', (target['playlist_scope_id'], owner, expected[1])).rowcount
        if changed != 1:
            raise ValueError('Radio checkpoint no longer has a native owner')

    @synchronized
    def reserve_file(self, owner, integrity):
        with self.conn.atomic(join=True):
            return collection_file_writes.reserve(self.conn, 'radio-session', owner, integrity)

    @snapshot_read
    def checkpoint_facts(self):
        header = self.conn.execute('SELECT s.*,p.id AS local_playlist_id FROM radio_sessions s '
            'LEFT JOIN playlist_scopes scope ON scope.id=s.playlist_scope_id '
            'LEFT JOIN active_playlists p ON p.playlist_scope_id=s.playlist_scope_id '
            "AND (p.account_id IS s.account_id OR (scope.kind='app' AND s.account_id IS NULL)) "
            'WHERE s.selected=1').fetchone()
        queue = [dict(row) for row in self.conn.execute('SELECT q.*,r.identity_key FROM radio_queue_items q '
            'JOIN recordings r ON r.id=q.recording_id WHERE q.session_id=? ORDER BY q.position', (header['id'],))] if header else []
        return {'header': dict(header) if header else None, 'queue': queue}

    @snapshot_read
    def save_facts(self, owner):
        head = self.conn.execute('SELECT id,revision,recovery_filename,recovery_digest,recovery_bytes '
                                 'FROM radio_sessions WHERE selected=1').fetchone()
        existing = self.conn.execute('SELECT account_id,revision FROM radio_sessions WHERE id=? AND revision IS NOT NULL',
                                     (owner,)).fetchone()
        return {'head': dict(head) if head else None, 'existing': dict(existing) if existing else None}

    @synchronized
    def publish(self, state, phase, revision, reference, queue, *, file_id, expected, now):
        owner, account = state['episode_id'], state['identity']
        with self.conn.atomic(join=True):
            head = self.conn.execute(radio_storage.SELECTED_REVISION).fetchone()
            if (tuple(head) if head else None) != expected:
                raise ValueError('Radio session changed in another worker; reload its checkpoint')
            collection_file_writes.complete(self.conn, file_id, 'radio-session', owner, reference)
            # The app playlist can acquire a YouTube mirror account without
            # changing the accountless Radio episode that owns this scope.
            row = self.conn.execute('SELECT p.playlist_scope_id FROM active_playlists p '
                "JOIN playlist_scopes s ON s.id=p.playlist_scope_id AND s.kind='app' "
                'WHERE p.id=?', (state['local_id'],)).fetchone()
            if row is None:
                raise ValueError('Radio app playlist no longer exists')
            scope = row[0]
            radio_storage.write_checkpoint(self.conn, owner, account, scope, phase, revision, reference, now,
                                           observed=head[0] if head else None)
            self._publish_queue(owner, queue, new_session=head is None or head[0] != owner)
            if head is None or head[0] != owner:
                radio_storage.select_session(self.conn, owner)
        return owner, revision

    def _publish_queue(self, owner, queue, *, new_session):
        if not new_session:
            current = [tuple(row) for row in self.conn.execute(
                'SELECT position,recording_id,entry_id,video_id,state FROM radio_queue_items '
                'WHERE session_id=? ORDER BY position', (owner,))]
            if current == queue:
                return
            self.conn.execute('DELETE FROM radio_queue_items WHERE session_id=?', (owner,))
        if queue:
            self.conn.execute('INSERT INTO radio_queue_items VALUES ' + ','.join('(?,?,?,?,?,?)' for _ in queue),
                              [value for row in queue for value in (owner, *row)])

    @snapshot_read
    def playlist_ids(self):
        with setting_reads(self._store, (radio_provenance.UNRESOLVED,)):
            return radio_provenance.ids(self.conn)

    @synchronized
    def remember_playlists(self, playlists, account=None):
        with self.conn.atomic(join=True):
            for playlist in playlists:
                radio_provenance.remember(self.conn, playlist, account)
