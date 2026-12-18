"""SQL checkpoint owners, queue references and revision admission for Radio."""

from yt_playlist.repos import radio_provenance, radio_storage
from yt_playlist.repos.base import Repo, lookup_read, snapshot_read, synchronized
from yt_playlist.repos import collection_file_writes
from yt_playlist.repos import collection_recovery_epoch
from yt_playlist.repos.state_document_files import PLAYBACK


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
        row = self.conn.execute('SELECT id FROM radio_sessions WHERE first_sounds_active=1').fetchone()
        return PLAYBACK.read(self.conn, f'first-sounds:{row[0]}') if row else None

    @synchronized
    def save_first_sounds(self, value, *, new=False):
        episode = value['episode_id']
        with self.conn.atomic(), collection_recovery_epoch.changing(
                self.conn, 'radio_sessions', 'first_sounds_active=1 AND id<>?', (episode,)):
            if new:
                for old, in self.conn.execute('SELECT id FROM radio_sessions WHERE first_sounds_active=1 AND id<>?', (episode,)):
                    PLAYBACK.clear(self.conn, f'first-sounds:{old}')
                self.conn.execute('DELETE FROM radio_sessions WHERE first_sounds_active=1 AND id<>?', (episode,))
                self.conn.execute("INSERT INTO radio_sessions(id,status,first_sounds_active) VALUES (?,'reserved',1)", (episode,))
            else:
                changed = self.conn.execute('UPDATE radio_sessions SET first_sounds_active=1 WHERE id=? AND first_sounds_active=1',
                                            (episode,)).rowcount
                if changed != 1:
                    raise ValueError('First sounds checkpoint no longer owns playback')
            PLAYBACK.write(self.conn, f'first-sounds:{episode}', value)

    @lookup_read
    def launch_receipts(self):
        return dict(self.conn.execute('SELECT launch_id,id FROM radio_sessions WHERE launch_id IS NOT NULL'))

    def _record_launch(self, launch_id, episode):
        if not isinstance(launch_id, str) or not launch_id:
            raise ValueError('Radio launch token must be a non-empty string')
        return self.conn.execute("""
            INSERT INTO radio_sessions(id,status,launch_id)
            SELECT ?,'reserved',? WHERE NOT EXISTS (
                SELECT 1 FROM radio_sessions WHERE launch_id=?
            )
            ON CONFLICT(id) DO UPDATE SET launch_id=excluded.launch_id
            WHERE radio_sessions.launch_id IS NULL AND radio_sessions.first_sounds_active=0
        """, (episode, launch_id, launch_id)).rowcount == 1

    @synchronized
    def reserve_launch(self, launch_id, episode):
        """Record ownership before playlist creation."""
        with self.conn.atomic():
            return launch_id is None or self._record_launch(launch_id, episode)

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
    def journal_header(self, episode):
        row = self.conn.execute('SELECT * FROM radio_sessions WHERE id=? AND revision IS NOT NULL',
                                (episode,)).fetchone()
        return dict(row) if row else None

    @snapshot_read
    def occurrence_track(self, episode, occurrence):
        """Resolve an episode playlist occurrence to its recording and duration for late journal exits."""
        from yt_playlist.repos.playlist_entry_rules import resolved_recording_id_sql
        row = self.conn.execute(f'''
            SELECT saved.id AS recording_id, t.duration_s AS duration
            FROM radio_sessions rs
            JOIN playlist_scopes scope ON scope.id=rs.playlist_scope_id
            JOIN active_playlists p ON p.playlist_scope_id=rs.playlist_scope_id
             AND (p.account_id IS rs.account_id OR (scope.kind='app' AND rs.account_id IS NULL))
            JOIN playlist_items i ON i.playlist_id=p.id AND i.id=?
            JOIN track_sources s ON s.id=i.track_source_id
            JOIN catalog_tracks t ON t.id=s.id
            JOIN recordings origin ON origin.id=COALESCE(i.recording_id,s.recording_id)
            JOIN recordings current ON current.id=s.recording_id
            JOIN recordings saved ON saved.id={resolved_recording_id_sql()}
            WHERE rs.id=?
            LIMIT 1
        ''', (occurrence, episode)).fetchone()
        return dict(row) if row else None

    def _episode_plays(self, episode, start, end):
        # The same playlist can be reported by its app scope or its YouTube mirror.
        # Local listening captures carry the playlist membership instead.
        scope, mirror = self.conn.execute('''
            SELECT s.playlist_scope_id,p.provider_playlist_id FROM radio_sessions s
            LEFT JOIN playlist_scopes p ON p.id=s.playlist_scope_id WHERE s.id=?
        ''', (episode,)).fetchone()
        plays = self.conn.execute('''
            SELECT recording_id,played_at,account_id,video_id,audible_s,local_completed_at,local_capture_id
            FROM play_events WHERE played_at BETWEEN ? AND ? AND recording_id IS NOT NULL
            AND (playlist_ytm_id IN (?,?) OR membership_ref_id IN (
                SELECT id FROM playlists WHERE playlist_scope_id=?))
            ORDER BY played_at,id
        ''', (start, end, scope, mirror, scope))
        return scope, mirror, [dict(row) for row in plays]

    @snapshot_read
    def queue_observations(self, episode, playlist, start, end):
        """Match journal visits to the current playlist, including repeated recordings."""
        _, _, plays = self._episode_plays(episode, start, end)
        occurrences = [row[0] for row in self.conn.execute(
            'SELECT id FROM playlist_items WHERE playlist_id=? ORDER BY position', (playlist,))]
        return occurrences, plays

    @snapshot_read
    def journal_observations(self, episode, start, end):
        scope, mirror, plays = self._episode_plays(episode, start, end)
        feedback = self.conn.execute('''
            SELECT account_id,video_id,kind,at,
                rating_advance,rating_status AS status
            FROM player_events WHERE at BETWEEN ? AND ?
            AND kind IN ('next','ended','track_exit','bye','confirmed_rating')
            AND (kind!='bye' OR continuation IS NOT 1)
            AND (playlist_ytm_id IN (?,?) OR (kind='confirmed_rating' AND playlist_ytm_id IS NULL))
            ORDER BY at,id
        ''', (start, end, scope, mirror))
        return plays, [dict(row) for row in feedback]

    @snapshot_read
    def save_facts(self, owner):
        head = self.conn.execute('SELECT id,revision,recovery_filename,recovery_digest,recovery_bytes '
                                 'FROM radio_sessions WHERE selected=1').fetchone()
        existing = self.conn.execute('SELECT account_id,revision FROM radio_sessions WHERE id=? AND revision IS NOT NULL',
                                     (owner,)).fetchone()
        return {'head': dict(head) if head else None, 'existing': dict(existing) if existing else None}

    @synchronized
    def publish(self, state, phase, revision, reference, queue, *, file_id, expected, now, archive=None):
        owner, account = state['episode_id'], state['identity']
        with self.conn.atomic(join=True):
            head = self.conn.execute(radio_storage.SELECTED_REVISION).fetchone()
            if (tuple(head) if head else None) != expected:
                raise ValueError('Radio session changed in another worker; reload its checkpoint')
            owners = (owner, head[0] if head else owner)
            before = collection_recovery_epoch.references(self.conn, 'radio_sessions', 'id IN (?,?)', owners)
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
                                           observed=head[0] if head else None, notify=False)
            self._publish_queue(owner, queue, new_session=head is None or head[0] != owner)
            if head is None or head[0] != owner:
                if archive is not None:
                    previous = head[0]
                    archive_id, archived = archive
                    collection_file_writes.complete(self.conn, archive_id, 'radio-session', previous, archived)
                    self.conn.execute("""UPDATE radio_sessions SET status='stopped',revision=revision+1,
                        recovery_filename=?,recovery_digest=?,recovery_bytes=? WHERE id=?""",
                        (*archived, previous))
                    self.conn.execute('DELETE FROM radio_queue_items WHERE session_id=?', (previous,))
                radio_storage.select_session(self.conn, owner)
            if before != collection_recovery_epoch.references(self.conn, 'radio_sessions', 'id IN (?,?)', owners):
                collection_recovery_epoch.changed(self.conn)
        return owner, revision

    @synchronized
    def update_archived(self, owner, revision, reference, updated_at, *, file_id):
        with self.conn.atomic(join=True):
            before = collection_recovery_epoch.references(self.conn, 'radio_sessions', 'id=?', (owner,))
            collection_file_writes.complete(self.conn, file_id, 'radio-session', owner, reference)
            changed = self.conn.execute("""
                UPDATE radio_sessions
                SET status='stopped', revision=revision+1,
                    recovery_filename=?, recovery_digest=?, recovery_bytes=?,
                    updated_at=MAX(COALESCE(updated_at, ?), ?)
                WHERE id=? AND selected=0 AND revision=?
            """, (*reference, updated_at, updated_at, owner, revision)).rowcount
            if changed != 1:
                raise ValueError('Archived Radio session changed in another worker')
            if before != collection_recovery_epoch.references(self.conn, 'radio_sessions', 'id=?', (owner,)):
                collection_recovery_epoch.changed(self.conn)
            return True

    def _publish_queue(self, owner, queue, *, new_session):
        from yt_playlist.core import sqlite as sqlite3
        if not new_session:
            current = [tuple(row) for row in self.conn.execute(
                'SELECT position,recording_id,entry_id,video_id,state FROM radio_queue_items '
                'WHERE session_id=? ORDER BY position', (owner,))]
            if current == queue:
                return
            self.conn.execute('DELETE FROM radio_queue_items WHERE session_id=?', (owner,))
        if queue:
            for _position, recording_id, entry_id, video_id, _state in queue:
                if video_id is not None and not self.conn.execute(
                    'SELECT 1 FROM track_sources WHERE video_id=? AND recording_id=?',
                    (video_id, recording_id),
                ).fetchone():
                    raise sqlite3.IntegrityError('Radio source belongs to another recording')
                if entry_id is not None and not self.conn.execute(
                    'SELECT 1 FROM track_sources WHERE id=? AND recording_id=? AND video_id IS ?',
                    (entry_id, recording_id, video_id),
                ).fetchone():
                    raise sqlite3.IntegrityError('Radio source belongs to another recording')
            self.conn.execute('INSERT INTO radio_queue_items VALUES ' + ','.join('(?,?,?,?,?,?)' for _ in queue),
                              [value for row in queue for value in (owner, *row)])

    @snapshot_read
    def playlist_ids(self):
        return radio_provenance.ids(self.conn)

    @synchronized
    def remember_playlists(self, playlists, account=None):
        with self.conn.atomic(join=True):
            for playlist in playlists:
                radio_provenance.remember(self.conn, playlist, account)
