"""Canonical artist references, ordered credits, and name lookup for display boundaries."""
from contextlib import contextmanager
import json

from yt_playlist.core import artist_policy
from yt_playlist.repos import artist_credit_storage as artist_credits
from yt_playlist.repos import artist_catalog as artists
from yt_playlist.repos.artist_keys import canonical_id
from yt_playlist.repos.state_document_files import REDIRECTS
from yt_playlist.repos.catalog_query import LIBRARY_RECORDINGS_SQL, enrichment_recordings_sql
from yt_playlist.repos.state_document_files import WORKERS
from yt_playlist.repos import catalog_grooming
from yt_playlist.repos.base import Repo, lookup_read, synchronized, snapshot_read
from yt_playlist.core.sql import chunked, in_placeholders


def _credit_rows(rows):
    return [{**dict(row), 'browse_ids': sorted(json.loads(row['browse_ids']))} for row in rows]


class ArtistRepo(Repo):
    def _groom_subject(self, identity):
        candidates = {identity}
        candidates.update(row[0] for row in self.conn.execute('''
            WITH aliases AS MATERIALIZED (
                SELECT artist_id,groom_artist_name(alias) AS name FROM artist_aliases)
            SELECT DISTINCT COALESCE(a.redirect_artist_id,a.id)
            FROM aliases own JOIN aliases peer ON peer.name=own.name AND own.name<>''
            JOIN artists a ON a.id=peer.artist_id
            WHERE own.artist_id=?
        ''', (identity,)))
        placeholders = in_placeholders(candidates)
        bindings = {}
        for row in self.conn.execute(f'''
            SELECT a.id,a.contextual_credit,p.provider,p.provider_id
            FROM artists a JOIN artist_provider_ids p ON p.artist_id=a.id
            WHERE a.id IN ({placeholders}) AND a.redirect_artist_id IS NULL
            ORDER BY a.id,p.provider,p.provider_id
        ''', sorted(candidates)):
            artist = bindings.setdefault(row['id'], {'id': row['id'],
                'ambiguous': bool(row['contextual_credit']), 'providers': []})
            artist['providers'].append([row['provider'], row['provider_id']])
        return {'artist_id': identity, 'artists': list(bindings.values())}

    def next_groom_subject(self, now, *, independent_only=False):
        """Names select investigation candidates; explicit provider links judge them."""
        with self._store.read_snapshot() as snapshot:
            reader = type(self)(snapshot.store)
            previous = dict(WORKERS.read(reader.conn, 'catalog_artist_identity_sweep') or {})
            state = dict(previous)
            cursor, next_at = ('independent_cursor', 'independent_next_at') if independent_only else ('cursor', 'next_at')
            if now < state.get(next_at, 0):
                return None
            scope = enrichment_recordings_sql(
                'SELECT id,identity_key FROM recordings WHERE id=s.recording_id')
            # Keep this a per-pair lookup. Without LIMIT SQLite 3.55 can flatten
            # EXISTS and scan all artists for each independent provider ID.
            independent = '''AND EXISTS (
                SELECT 1 FROM artist_provider_ids available
                WHERE available.artist_id IN (a.id,other.id)
                  AND available.provider IN ('musicbrainz','discogs')
                LIMIT 1)''' if independent_only else ''
            row = reader.conn.execute(f'''
                WITH aliases AS MATERIALIZED (
                    SELECT artist_id,groom_artist_name(alias) AS name FROM artist_aliases)
                SELECT DISTINCT a.id FROM artists a
                JOIN aliases own ON own.artist_id=a.id
                JOIN aliases peer ON peer.name=own.name AND own.name<>''
                JOIN artists other ON other.id=peer.artist_id
                JOIN entry_artists c ON c.artist_id=a.id
                JOIN track_sources s ON s.id=c.entry_id
                WHERE a.id>? AND a.redirect_artist_id IS NULL AND a.provisional=0
                  AND a.contextual_credit=0 AND other.redirect_artist_id IS NULL
                  AND other.id<>a.id AND other.provisional=0 AND other.contextual_credit=0
                  {independent}
                  AND EXISTS (SELECT 1 FROM ({scope}))
                ORDER BY a.id LIMIT 1
            ''', (0 if next_at in state else state.get(cursor, 0),)).fetchone()
            if row is None:
                state.pop(cursor, None)
                state[next_at] = now + 3600

                def save_checkpoint():
                    with self._lock:
                        if dict(WORKERS.read(self.conn, 'catalog_artist_identity_sweep') or {}) != previous:
                            return
                        WORKERS.write(self.conn, 'catalog_artist_identity_sweep', state)

                snapshot.publish(save_checkpoint)
                return None
            return reader._groom_subject(row[0])

    @synchronized
    def groom_subject_unchanged(self, subject):
        return self._groom_subject(subject['artist_id']) == subject

    @synchronized
    def finish_groom_subject(self, subject, *, independent_only=False):
        with self.conn.atomic(join=True):
            state = dict(WORKERS.read(self.conn, 'catalog_artist_identity_sweep') or {})
            cursor, next_at = ('independent_cursor', 'independent_next_at') if independent_only else ('cursor', 'next_at')
            state.pop(next_at, None)
            state[cursor] = subject['artist_id']
            WORKERS.write(self.conn, 'catalog_artist_identity_sweep', state)

    @synchronized
    def move_provider_ids(self, previous, target):
        self.conn.execute('UPDATE artist_provider_ids SET artist_id=? WHERE artist_id=?', (target, previous))

    @synchronized
    def queue_version_groom(self, identity):
        first = self.conn.execute('''
            SELECT MIN(s.recording_id) FROM entry_artists c
            JOIN track_sources s ON s.id=c.entry_id WHERE c.artist_id=?
        ''', (identity,)).fetchone()[0]
        if first is None:
            return
        state = catalog_grooming._state(self.conn)
        state['version_cursor'] = min(state.get('version_cursor', first - 1), first - 1)
        state.update(song_versions_done=False, album_done=False)
        WORKERS.write(self.conn, catalog_grooming.STATE, state)

    @contextmanager
    def transaction(self):
        with self._lock:
            with self.conn.atomic(join=True):
                # Reserve before selecting a missing identity shared by competing writers.
                self.conn.execute('UPDATE artists SET name=name WHERE 0')
                yield

    @lookup_read
    def reference_rows(self, identities, names):
        """Existing numeric references and exact aliases, queried in bounded batches."""
        references, aliases = {}, {name: set() for name in names}
        for values, column, source in ((list(set(identities)), 'a.id', 'artists a'),
                                       (list(aliases), 'l.alias', 'artist_aliases l JOIN artists a ON a.id=l.artist_id')):
            for batch in chunked(values):
                placeholders = in_placeholders(batch)
                for row in self.conn.execute(
                        f'SELECT {column},COALESCE(a.redirect_artist_id,a.id) FROM {source} '
                        f'WHERE {column} IN ({placeholders})', batch):
                    if column == 'a.id':
                        references[row[0]] = row[1]
                    else:
                        aliases[row[0]].add(row[1])
        return references, aliases

    @snapshot_read
    def alias_rows(self):
        return self._epoch_cached(
            '_artist_alias_index_cache',
            ('artist_aliases', 'artists'),
            lambda: artist_policy.AliasIndex(
                self.conn.execute(
                    'SELECT COALESCE(a.redirect_artist_id,a.id) artist_id,l.alias '
                    'FROM artist_aliases l JOIN artists a ON a.id=l.artist_id'
                )
            ),
        )

    @snapshot_read
    def public_key_inputs(self, identities):
        names = {}
        values = list(set(identities))
        for batch in chunked(values):
            names.update(self.conn.execute('SELECT id,name FROM artists WHERE id IN (' +
                                           in_placeholders(batch) + ')', batch))
        return names, self.alias_rows() if values else []

    @synchronized
    def provider_id(self, provider, provider_id):
        row = self.conn.execute('SELECT artist_id FROM artist_provider_ids WHERE provider=? AND provider_id=?',
                                (provider, provider_id)).fetchone()
        return canonical_id(self.conn, row[0]) if row else None

    @synchronized
    def provisional_id(self, name):
        row = self.conn.execute('SELECT id FROM artists WHERE provisional=1 AND name=? AND redirect_artist_id IS NULL '
            'ORDER BY id LIMIT 1', (name,)).fetchone()
        return row[0] if row else None

    @synchronized
    def identity_providers(self, identity):
        return dict(self.conn.execute('SELECT provider,provider_id FROM artist_provider_ids WHERE artist_id=?',
                                      (identity,)))

    @synchronized
    def create(self, name, *, provisional):
        return self.conn.execute('INSERT INTO artists(name,provisional) VALUES (?,?)',
                                  (name, int(provisional))).lastrowid

    @synchronized
    def add_provider(self, identity, provider, provider_id):
        self.conn.execute('INSERT INTO artist_provider_ids VALUES (?,?,?)', (provider, provider_id, identity))

    @synchronized
    def add_alias(self, identity, name, source):
        self.conn.execute('INSERT OR IGNORE INTO artist_aliases VALUES (?,?,?)', (identity, name, source))

    @synchronized
    def identity_inputs(self, identity):
        row = self.conn.execute(
            'SELECT a.id,a.provisional,a.contextual_credit,'
            'EXISTS(SELECT 1 FROM artist_provider_ids WHERE artist_id=a.id) '
            'FROM artists original JOIN artists a ON a.id=COALESCE(original.redirect_artist_id,original.id) '
            'WHERE original.id=?', (identity,)).fetchone()
        if row is None:
            return dict(id=identity, exists=False, provisional=False, identified=False, ambiguous=False)
        return dict(id=row[0], exists=True, provisional=bool(row[1]), identified=bool(row[3]), ambiguous=bool(row[2]))

    @synchronized
    def promote(self, identity):
        self.conn.execute('UPDATE artists SET provisional=0 WHERE id=?', (identity,))

    @synchronized
    def credit_subject_candidates(self, existing, name):
        return {canonical_id(self.conn, row['artist_id']) for row in existing
            if row['credit'] == name or self.conn.execute(
                'SELECT 1 FROM artist_aliases WHERE artist_id=? AND alias=?', (row['artist_id'], name)).fetchone()}

    @synchronized
    def has_alias(self, identity, name):
        return self.conn.execute('SELECT 1 FROM artist_aliases WHERE artist_id=? AND alias=?', (identity, name)).fetchone() is not None

    @snapshot_read
    def release_context(self, album_id, previous):
        return {'identity': self.identity_inputs(previous),
            'other_albums': [row[0] for row in self.conn.execute(
                'SELECT album_id FROM album_artists WHERE artist_id=? AND album_id<>?', (previous, album_id))],
            'other_entries': [row[0] for row in self.conn.execute(f'SELECT ta.entry_id FROM {self.entry_artists_table} ta '
                'WHERE ta.artist_id=? AND NOT EXISTS(SELECT 1 FROM album_tracks at '
                'WHERE at.album_id=? AND at.entry_id=ta.entry_id)', (previous, album_id))]}

    @synchronized
    def mark_ambiguity(self, identity):
        with self.conn.atomic(join=True):
            artists.mark_ambiguity(self.conn, identity)

    @synchronized
    def reconcile_identity(self, previous, target, source, now, *, redirect_source=None):
        with self.conn.atomic(join=True):
            artists.redirect(self.conn, previous, target, redirect_source or source, now)
            changes = artist_credits.reconcile_current(self.conn, previous, target, source, now)
            self.conn.execute('UPDATE album_artists SET artist_id=? WHERE artist_id=?', (target, previous))
            self.conn.execute('INSERT OR IGNORE INTO artist_aliases SELECT ?,alias,source FROM artist_aliases WHERE artist_id=?',
                              (target, previous))
            self.conn.execute('UPDATE main.spotify_history_listens SET artist_id=? WHERE artist_id=?', (target, previous))
            artist_credits.publish(self.conn, changes)

    @snapshot_read
    def credit_inputs(self, entry_id):
        return {'entry_id': entry_id,
                'artists': [row[0] for row in self.conn.execute(
                    f'SELECT artist_id FROM {self.entry_artists_table} WHERE entry_id=? ORDER BY position', (entry_id,))]}

    @lookup_read
    def credit_observation_inputs(self, entry_id):
        return {'entry_id': entry_id, 'credits': [dict(row) for row in self.conn.execute(
            f'SELECT * FROM {self.entry_artists_table} WHERE entry_id=? ORDER BY position', (entry_id,))]}

    @synchronized
    def credit_observation_count(self, entry_id):
        return self.conn.execute(
            'SELECT count(*) FROM artist_credit_observations WHERE entry_id=?', (entry_id,)).fetchone()[0]

    @synchronized
    def store_credit(self, entry_id, credit, source, now, *, delivery_key=None, proof=None):
        with self.conn.atomic(join=True):
            version = artist_credits.intern(self.conn, credit)
            observation, select = artist_credits.capture(self.conn, entry_id, version, source, now,
                delivery_key=delivery_key)
            if proof is not None:
                REDIRECTS.write(self.conn, f'credit-observation:{observation}', proof)
            if select:
                change = artist_credits.select(self.conn, entry_id, observation)
                artist_credits.publish(self.conn, (change,))

    @synchronized
    def artist_row(self, identity):
        return self.artist_rows([identity]).get(identity)

    @synchronized
    def artist_rows(self, identities):
        ids = list(dict.fromkeys(identities))
        if not ids:
            return {}
        rows = {}
        for batch in chunked(ids):
            placeholders = in_placeholders(batch)
            for row in self.conn.execute(
                f'SELECT id,name,provisional FROM artists WHERE id IN ({placeholders})', batch,
            ):
                rows[row['id']] = {**dict(row), 'provider_ids': {}}
            for row in self.conn.execute(
                f'SELECT * FROM artist_provider_ids WHERE artist_id IN ({placeholders})', batch,
            ):
                if row['artist_id'] in rows:
                    rows[row['artist_id']]['provider_ids'][row['provider']] = row['provider_id']
        return rows

    @snapshot_read
    def album_navigation_credits(self, browse_ids):
        """Ordered credits for the exact albums on an index, in bounded reads."""
        values = list(dict.fromkeys(browse for browse in browse_ids if browse))
        result = {browse: [] for browse in values}
        for batch in chunked(values):
            placeholders = in_placeholders(batch)
            for row in self.conn.execute(
                    'SELECT p.provider_id,aa.artist_id,aa.credit,a.name '
                    'FROM album_provider_ids p JOIN album_artists aa ON aa.album_id=p.album_id '
                    'JOIN artists a ON a.id=aa.artist_id '
                    f"WHERE p.provider='youtube' AND p.provider_id IN ({placeholders}) "
                    'ORDER BY p.provider_id,aa.position', batch):
                result[row['provider_id']].append(dict(row))
        return result

    @synchronized
    def album_credits(self, browse_id):
        # Provider aliases belong to one artist, not additional credit positions.
        # Keep their lookup scalar so identity grooming cannot multiply credits.
        return _credit_rows(self.conn.execute(
            'SELECT aa.*,a.name,(SELECT json_group_array(provider_id) FROM artist_provider_ids '
            "WHERE artist_id=a.id AND provider='youtube') browse_ids FROM album_provider_ids p "
            'JOIN album_artists aa ON aa.album_id=p.album_id JOIN artists a ON a.id=aa.artist_id '
            "WHERE p.provider='youtube' AND p.provider_id=? ORDER BY aa.position", (browse_id,)))

    @synchronized
    def track_credits(self, entry_id):
        return _credit_rows(self.conn.execute(
            'SELECT ta.*,a.name,(SELECT json_group_array(provider_id) FROM artist_provider_ids '
            "WHERE artist_id=a.id AND provider='youtube') browse_ids "
            f'FROM {self.entry_artists_table} ta JOIN artists a ON a.id=ta.artist_id '
            'WHERE entry_id=? ORDER BY position', (entry_id,)))

    @synchronized
    def video_credits(self, video_id):
        row = self.conn.execute('SELECT id FROM catalog_tracks WHERE video_id=?', (video_id,)).fetchone()
        return self.track_credits(row[0]) if row else []

    @snapshot_read
    def video_credits_many(self, video_ids):
        unique = list(dict.fromkeys(vid for vid in video_ids if vid))
        result = {vid: [] for vid in unique}
        for batch in chunked(unique):
            marks = in_placeholders(batch)
            by_video = {}
            for row in self.conn.execute(
                    f'SELECT video_id, MIN(id) AS id FROM catalog_tracks '
                    f'WHERE video_id IN ({marks}) GROUP BY video_id', batch):
                by_video[row['id']] = row['video_id']
            if not by_video:
                continue
            entry_ids = list(by_video)
            emarks = in_placeholders(entry_ids)
            for row in self.conn.execute(
                    'SELECT ta.entry_id,ta.artist_id,ta.credit,a.name '
                    f'FROM {self.entry_artists_table} ta JOIN artists a ON a.id=ta.artist_id '
                    f'WHERE ta.entry_id IN ({emarks}) ORDER BY ta.entry_id,ta.position', entry_ids):
                result[by_video[row['entry_id']]].append(dict(row))
        return result

    @synchronized
    def track_artist_ids(self, *, library=False, keys=None):
        params = tuple(dict.fromkeys(keys)) if keys is not None else ()
        if keys is not None and not params:
            return {}
        membership = f'JOIN ({LIBRARY_RECORDINGS_SQL}) l ON l.recording_id=r.id ' if library else ''
        requested = ''
        if params:
            placeholders = in_placeholders(params)
            requested = f'WHERE r.identity_key IN ({placeholders})'
        rows = self.conn.execute(
            'SELECT DISTINCT r.identity_key,ta.artist_id FROM recordings r '
            f'JOIN track_sources e ON e.recording_id=r.id JOIN {self.entry_artists_table} ta ON ta.entry_id=e.id '
            + membership + requested, params)
        out = {}
        for key, aid in rows:
            out.setdefault(key, set()).add(aid)
        return out

    @snapshot_read
    def artist_names_many(self, identities):
        values = list(dict.fromkeys(int(identity) for identity in identities if identity is not None))
        result = {}
        for batch in chunked(values):
            placeholders = in_placeholders(batch)
            result.update(self.conn.execute(
                f'SELECT id, name FROM artists WHERE id IN ({placeholders})', batch))
        return result

    @snapshot_read
    def track_keys_for_artists(self, artist_ids):
        values = list(dict.fromkeys(artist_ids))
        if not values:
            return {}
        out = {}
        for batch in chunked(values):
            placeholders = in_placeholders(batch)
            for key, aid in self.conn.execute(
                'SELECT DISTINCT r.identity_key, ta.artist_id '
                f'FROM {self.entry_artists_table} ta '
                'JOIN track_sources e ON e.id=ta.entry_id '
                'JOIN recordings r ON r.id=e.recording_id '
                f'WHERE ta.artist_id IN ({placeholders})',
                batch,
            ):
                out.setdefault(key, set()).add(aid)
        return out
