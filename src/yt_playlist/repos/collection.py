"""CollectionRepo: saved-album CRUD plus the aggregate playlist and saved-album
library views that power the collection pages.
"""
from collections import OrderedDict
from contextlib import contextmanager
from yt_playlist.repos.album_queries import FETCH_STATE, PRIMARY_IDS, SAVED, TRACK_LINKS
from yt_playlist.repos.catalog_query import EXPLICIT_TRACKS_SQL
from yt_playlist.repos import (
    artist_catalog as artist_catalog,
    album_catalog as album_catalog,
    album_memberships,
    album_tracklists,
    library_pages,
    listening_views,
    recording_library,
    recommendation_invalidation,
    vibe_model_queries,
)

from yt_playlist.repos.base import Repo, synchronized, snapshot_read, lookup_read
from yt_playlist.core.sql import chunked, in_placeholders


_PUBLISHED_OCCURRENCE_TRACKLISTS = (
    "SELECT p.provider_id FROM album_provider_ids p JOIN albums a ON a.id=p.album_id "
    "JOIN album_tracklists t ON t.id=a.current_tracklist_id WHERE p.provider='youtube' "
    # A list of owned files is not the YouTube release.
    "AND t.provider='youtube' AND t.status='complete' AND t.expected_count>0 AND t.expected_count="
    "(SELECT count(*) FROM album_track_occurrences o WHERE o.tracklist_id=t.id) "
)
_COMPLETE_OCCURRENCE_TRACKLISTS = _PUBLISHED_OCCURRENCE_TRACKLISTS + (
    "AND NOT EXISTS(SELECT 1 FROM album_track_occurrences o WHERE o.tracklist_id=t.id "
    "AND NOT EXISTS(SELECT 1 FROM album_occurrence_sources s "
    "JOIN track_sources m ON m.id=s.entry_id AND m.library_origin IS NOT NULL "
    "WHERE s.occurrence_id=o.id))"
)


class CollectionRepo(Repo):
    @synchronized
    def reconcile_local_albums(self, now):
        if not self.conn.execute("SELECT 1 FROM album_provider_ids WHERE provider='local' LIMIT 1").fetchone():
            return
        from yt_playlist.repos import local_sources
        local_sources.publish_albums(self.conn, local_sources.load(self.conn, now), now)

    def __init__(self, store):
        super().__init__(store)
        self._alias_checks = OrderedDict()

    @snapshot_read
    def taste_album_inputs(self, *, history=True):
        return self._store.memoized_read(('album-taste-inputs', history), lambda: self._taste_album_inputs(history))

    def _taste_album_inputs(self, history):
        from yt_playlist.repos import genre_contract
        genre = genre_contract.expression('a')
        rows = self.conn.execute(
            f"SELECT a.id,a.title,a.artist,p.provider_id browse,a.year,{genre} AS genre,a.thumbnail,"
            "at.id occurrence,at.is_full,f.complete,f.expected_track_count,"
            "COALESCE(r.identity_key,er.identity_key,at.legacy_track_key) key,"
            "EXISTS(SELECT 1 FROM saved_album_memberships m WHERE m.album_id=a.id) saved "
            f"FROM albums a JOIN {self.album_tracks_table} at ON at.album_id=a.id "
            "LEFT JOIN track_sources e ON e.id=at.entry_id "
            "LEFT JOIN recordings er ON er.id=e.recording_id "
            "LEFT JOIN recordings r ON r.id=at.recording_id "
            f"LEFT JOIN {FETCH_STATE} f ON f.album_id=a.id "
            f"JOIN {PRIMARY_IDS} p ON p.album_id=a.id AND p.provider='youtube'").fetchall()
        album_keys = {row['key'] for row in rows if row['key']}
        if history and album_keys:
            days = {
                row['identity_key']: row['days']
                for row in self.conn.execute(
                    'SELECT identity_key,COUNT(DISTINCT day) days FROM listening_days GROUP BY identity_key'
                )
                if row['identity_key'] in album_keys
            }
        else:
            days = {}
        return {'tracks': [dict(row) for row in rows], 'days': days}

    @lookup_read
    def tracklist_inputs(self, album_id, keys):
        inputs = {}
        keys = list(dict.fromkeys(keys))
        for page in chunked(keys):
            placeholders = in_placeholders(page)
            for row in self.conn.execute('SELECT id,identity_key FROM recordings WHERE identity_key IN (' + placeholders + ')', page):
                inputs[row['identity_key']] = {'recording_id': row['id'], 'entries': []}
            for row in self.conn.execute('SELECT DISTINCT e.id,r.identity_key FROM track_sources e '
                    'JOIN recordings r ON r.id=e.recording_id JOIN album_tracks t ON t.entry_id=e.id '
                    'WHERE t.album_id=? AND r.identity_key IN (' + placeholders + ')', (album_id, *page)):
                inputs[row['identity_key']]['entries'].append(row['id'])
        return inputs

    @synchronized
    def store_album_tracklist(self, album_id, browse_id, rows, *, ordered, complete, expected_count, now,
                              audio_playlist_id=None):
        if complete and isinstance(audio_playlist_id, str) and audio_playlist_id.strip():
            self.conn.execute("UPDATE album_provider_ids SET audio_playlist_id=? "
                              "WHERE provider='youtube' AND provider_id=? AND album_id=?",
                              (audio_playlist_id.removeprefix('RDAMPL'), browse_id, album_id))
        identity = album_tracklists.begin(self.conn, album_id, browse_id,
            capture_kind='provider' if ordered else 'legacy_full', order_status='known' if ordered else 'unknown',
            expected_count=expected_count, fetched_at=now)
        for row in rows:
            album_tracklists.occurrence(self.conn, identity, **row)
        album_tracklists.finish(self.conn, identity, complete=complete)

    @synchronized
    def store_album_share(self, album_id, browse_id, title, videos):
        album_tracklists.freeze(self.conn, album_id, browse_id, title, videos)

    @lookup_read
    def unreferenced_tracklists(self, browse_id):
        return [dict(row) for row in self.conn.execute('SELECT t.id,t.status FROM album_tracklists t '
            "WHERE t.provider='youtube' AND t.provider_id=? AND t.capture_kind='provider' "
            "AND t.status IN ('complete','partial') AND NOT EXISTS(SELECT 1 FROM albums a WHERE a.current_tracklist_id=t.id) "
            'ORDER BY t.status,t.id DESC', (browse_id,))]

    @synchronized
    def delete_tracklists(self, identities):
        identities = tuple(identities)
        previous = recording_library.affected(self.conn, tracklists=identities)
        evidence = album_tracklists.delete(self.conn, identities)
        recording_library.refresh(self.conn, previous, saved=False, listened=False)
        if identities:
            recommendation_invalidation.queue_refresh(self.conn)
        if evidence:
            vibe_model_queries.evidence_changed(self.conn)

    @snapshot_read
    def album_share_inputs(self, browse_id):
        aid = album_catalog.lookup(self.conn, browse_id)
        frozen = album_tracklists.cached_share(self.conn, aid, browse_id)
        if frozen:
            return {'layout': 'frozen', 'title': frozen['title'], 'videos': frozen['video_ids']}
        if not self.has_published_album_tracklist(browse_id):
            return {'layout': 'missing'}
        rows = self.conn.execute('SELECT o.position,e.video_id FROM albums a '
            'JOIN album_track_occurrences o ON o.tracklist_id=a.current_tracklist_id '
            "LEFT JOIN album_occurrence_sources s ON s.occurrence_id=o.id AND s.provider='youtube' AND s.entry_id="
            "(SELECT MIN(entry_id) FROM album_occurrence_sources WHERE occurrence_id=o.id AND provider='youtube') "
            'LEFT JOIN track_sources e ON e.id=s.entry_id WHERE a.id=? ORDER BY o.position', (aid,)).fetchall()
        title = self.conn.execute('SELECT title FROM albums WHERE id=?', (aid,)).fetchone()
        return {'layout': 'occurrences', 'title': title[0], 'items': [dict(row) for row in rows]}

    @snapshot_read
    def published_source_refs(self, browse_id):
        album_id = album_catalog.lookup(self.conn, browse_id)
        return [row[0] for row in self.conn.execute(
            'SELECT o.raw_source_ref FROM albums a '
            'JOIN album_track_occurrences o ON o.tracklist_id=a.current_tracklist_id '
            'WHERE a.id=? ORDER BY o.position', (album_id,))]

    @snapshot_read
    def observed_youtube_sources(self, browse_id):
        album_id = album_catalog.lookup(self.conn, browse_id)
        return {row[0] for row in self.conn.execute(
            'SELECT e.video_id FROM album_item_observations i JOIN track_sources e ON e.id=i.entry_id '
            'WHERE i.album_id=? AND e.video_id IS NOT NULL', (album_id,))}

    @synchronized
    def complete_album_tracklist_ids(self):
        """Fetched metadata alone does not mean every track was folded into the library."""
        return {row[0] for row in self.conn.execute(_COMPLETE_OCCURRENCE_TRACKLISTS)}

    @synchronized
    def is_album_tracklist_complete(self, browse_id):
        """Check one release using its provider ID, without enumerating the library."""
        return self.conn.execute(_COMPLETE_OCCURRENCE_TRACKLISTS + ' AND p.provider_id=?', (browse_id,)).fetchone() is not None

    @lookup_read
    def has_owned_files(self, browse_id):
        """Whether local files belong to this YouTube release."""
        return self.conn.execute(
            "SELECT 1 FROM album_provider_ids p JOIN album_provider_ids owned ON owned.album_id=p.album_id "
            "AND owned.provider='local' WHERE p.provider='youtube' AND p.provider_id=?",
            (browse_id,)).fetchone() is not None

    @lookup_read
    def has_published_album_tracklist(self, browse_id):
        """Provider completeness does not require saving every source to the library."""
        return self.conn.execute(_PUBLISHED_OCCURRENCE_TRACKLISTS + " AND p.provider_id=?",
                                 (browse_id,)).fetchone() is not None

    @lookup_read
    def playback_source_inputs(self, playlist_ytm_id, video_id, album_browse_id):
        playlist = self.conn.execute(
            "SELECT id,title FROM ("
            "  SELECT p.id,p.title,i.is_master FROM playlists p "
            "  JOIN accounts i ON i.id=p.account_id "
            "  WHERE p.is_current=1 AND p.playlist_scope_id=? "
            "  UNION ALL "
            "  SELECT p.id,p.title,i.is_master FROM playlist_scopes s "
            "  JOIN playlists p ON p.playlist_scope_id=s.id AND p.is_current=1 "
            "  JOIN accounts i ON i.id=p.account_id "
            "  WHERE s.provider_playlist_id=?"
            ") ORDER BY is_master DESC,id LIMIT 1",
            (playlist_ytm_id, playlist_ytm_id)).fetchone() if playlist_ytm_id else None
        if album_browse_id:
            albums = [dict(row) for row in self.conn.execute(
                "SELECT p.provider_id browse,a.title FROM albums a JOIN album_provider_ids p ON p.album_id=a.id "
                "WHERE p.provider='youtube' AND p.provider_id=?", (album_browse_id,))]
        elif self.album_tracks_table == 'album_tracks':
            albums = [dict(row) for row in self.conn.execute(
                "WITH target AS (SELECT id FROM track_sources WHERE video_id=? LIMIT 1), "
                "matched_albums AS ("
                "  SELECT al.id AS album_id, al.title FROM target t "
                "  JOIN album_occurrence_sources os ON os.entry_id=t.id "
                "  JOIN album_track_occurrences o ON o.id=os.occurrence_id "
                "  JOIN albums al ON al.current_tracklist_id=o.tracklist_id "
                "  WHERE NOT EXISTS ("
                "    SELECT 1 FROM album_occurrence_sources s2 "
                "    WHERE s2.occurrence_id=o.id "
                "      AND (s2.entry_id<os.entry_id OR (s2.entry_id=os.entry_id AND s2.provider<os.provider))"
                "  ) "
                "  UNION "
                "  SELECT al.id AS album_id, al.title FROM target t "
                "  JOIN album_item_observations i ON i.entry_id=t.id "
                "  JOIN albums al ON al.id=i.album_id"
                ") "
                "SELECT DISTINCT p.provider_id browse, m.title FROM matched_albums m "
                "JOIN album_provider_ids p ON p.album_id=m.album_id AND p.provider='youtube' AND p.is_primary=1 "
                "LIMIT 2", (video_id,))]
        else:
            albums = [dict(row) for row in self.conn.execute(
                f"SELECT DISTINCT p.provider_id browse,al.title FROM {self.album_tracks_table} a "
                "JOIN track_sources e ON e.id=a.entry_id JOIN albums al ON al.id=a.album_id "
                f"JOIN {PRIMARY_IDS} p ON p.album_id=a.album_id AND p.provider='youtube' "
                "WHERE e.video_id=? LIMIT 2", (video_id,))]
        return {'playlist': dict(playlist) if playlist else None, 'albums': albums}

    @snapshot_read
    def playback_context_entries(self, browse_id=None, *, album_id=None):
        """Current album publication, including its unresolved captured songs."""
        if type(album_id) is int and album_id > 0:
            clause, params = 'a.id=?', (album_id,)
        elif isinstance(browse_id, str) and browse_id:
            clause, params = ("a.id=(SELECT album_id FROM album_provider_ids "
                              "WHERE provider='youtube' AND provider_id=? LIMIT 1)"), (browse_id,)
        else:
            return []
        rows = [dict(row) for row in self.conn.execute('''
            SELECT o.id,a.id album_id,COALESCE(r.redirect_recording_id,r.id) recording_id,
                COALESCE(r.title,o.captured_title) title,COALESCE(r.artist,o.captured_credit) artist,
                o.raw_source_ref video_id,
                (SELECT p.provider_id FROM album_provider_ids p WHERE p.album_id=a.id
                 AND p.provider='youtube' ORDER BY p.provider_id LIMIT 1) album_browse_id
            FROM albums a
            JOIN album_track_occurrences o ON o.tracklist_id=a.current_tracklist_id
            LEFT JOIN recordings r ON r.id=o.recording_id
            WHERE ''' + clause + ' ORDER BY o.position,o.id', params)]
        return rows

    # --- saved albums (mirror of the YouTube Music library, synced locally) ---
    @contextmanager
    def membership_transaction(self):
        with self._lock, self.conn.atomic(join=True):
            self.conn.execute('UPDATE albums SET metadata_rank=metadata_rank WHERE 0')
            yield

    @synchronized
    def reset_saved_album_observations(self):
        self.conn.execute('UPDATE accounts SET saved_album_synced_at=NULL WHERE saved_album_synced_at IS NOT NULL')

    @synchronized
    def advance_album_revision(self, account_id):
        album_memberships.advance(self.conn, account_id)

    @synchronized
    def saved_album_revision(self, account_id):
        """Capture before remote work; snapshot commits compare under a write reservation."""
        return album_memberships.revision(self.conn, account_id)

    @snapshot_read
    def snapshot_inputs(self, accounts):
        accounts, result = list(dict.fromkeys(accounts)), {}
        for page in chunked(accounts):
            rows = self.conn.execute('SELECT id,active,saved_album_revision AS revision FROM accounts WHERE id IN (' +
                in_placeholders(page) + ')', page)
            result.update((row['id'], {'active': bool(row['active']), 'revision': row['revision']}) for row in rows)
        return result

    @lookup_read
    def saved_album_synced_at(self, account_id):
        row = self.conn.execute('SELECT saved_album_synced_at FROM accounts WHERE id=?', (account_id,)).fetchone()
        return row['saved_album_synced_at'] if row else None

    @lookup_read
    def all_active_albums_synced(self):
        return bool(self.conn.execute(
            'SELECT EXISTS(SELECT 1 FROM accounts WHERE active=1) AND NOT EXISTS('
            'SELECT 1 FROM accounts WHERE active=1 AND saved_album_synced_at IS NULL)').fetchone()[0])

    @synchronized
    def delete_album_memberships(self, account_id):
        albums = [row[0] for row in self.conn.execute(
            'SELECT album_id FROM saved_album_memberships WHERE account_id IS ?', (account_id,))]
        affected = recording_library.affected(self.conn, albums=albums)
        if account_id is None:
            self.conn.execute('UPDATE albums SET unattributed_saved_source=NULL,unattributed_saved_at=NULL '
                              "WHERE unattributed_saved_source IS NOT NULL AND unattributed_saved_source<>'local'")
        else:
            self.conn.execute('DELETE FROM account_albums WHERE account_id=?', (account_id,))
        return affected

    @synchronized
    def refresh_library(self, albums, previous=()):
        recording_library.refresh(self.conn, set(previous) | recording_library.affected(self.conn, albums=albums),
                                  saved=False, listened=False)
        recommendation_invalidation.queue_refresh(self.conn)

    @synchronized
    def save_album_membership(self, album_id, account_id):
        album_memberships.save(self.conn, album_id, account_id)

    @synchronized
    def set_local_album_saved(self, browse_id, saved, *, now):
        """Bookmark a registered local release without changing its files or YouTube."""
        with self.conn.atomic(join=True):
            album = album_catalog.local_album(self.conn, browse_id)
            if album is None:
                return False
            if saved:
                album_memberships.save(self.conn, album['id'], source='local', saved_at=now)
            else:
                self.conn.execute('UPDATE albums SET unattributed_saved_source=NULL,unattributed_saved_at=NULL '
                                  "WHERE id=? AND unattributed_saved_source='local'", (album['id'],))
            self.refresh_library((album['id'],))
            return True

    @synchronized
    def store_snapshot_observation(self, account_id, now):
        album_memberships.observe_snapshot(self.conn, account_id, now)

    @snapshot_read
    def saved_album_ids(self, *, browse_ids=None) -> set:
        sql = ('SELECT p.provider_id FROM album_provider_ids p JOIN saved_album_memberships m '
               "ON m.album_id=p.album_id WHERE p.provider='youtube'")
        requested = ()
        if browse_ids is not None:
            requested = tuple(dict.fromkeys(browse_ids))
            if not requested:
                return set()
            sql += ' AND p.provider_id IN (' + in_placeholders(requested) + ')'
        return {row[0] for row in self.conn.execute(sql, requested)}

    @synchronized
    def album_id(self, browse_id):
        return album_catalog.lookup(self.conn,browse_id)

    @synchronized
    def ensure_album_identity(self, browse_id):
        """Resolve or insert an empty release identity without observing metadata."""
        with self.conn.atomic():
            identity = album_catalog.lookup(self.conn, browse_id)
            if identity is None:
                identity = self.conn.execute('INSERT INTO albums(metadata_rank) VALUES (0)').lastrowid
                self.conn.execute("INSERT INTO album_provider_ids(provider,provider_id,album_id) VALUES ('youtube',?,?)",
                                  (browse_id, identity))
            return identity

    @snapshot_read
    def canonical_album_ids(self, browse_ids):
        unique = list(dict.fromkeys(bid for bid in browse_ids if bid))
        result = dict.fromkeys(unique)
        for batch in chunked(unique):
            placeholders = in_placeholders(batch)
            for bid, aid in self.conn.execute(
                "SELECT provider_id, album_id FROM album_provider_ids "
                f"WHERE provider='youtube' AND provider_id IN ({placeholders})",
                batch,
            ):
                result[bid] = aid
        return result

    @lookup_read
    def preferred_album_ids(self, browse_ids):
        """Resolve only proven aliases; unknown IDs and distinct editions stay independent."""
        ids = list(set(browse_ids))
        result = {bid: bid for bid in ids}
        for batch in chunked(ids):
            placeholders = in_placeholders(batch)
            result.update(self.conn.execute(
                'SELECT p.provider_id,preferred.provider_id FROM album_provider_ids p '
                f'JOIN {PRIMARY_IDS} preferred ON preferred.album_id=p.album_id '
                "AND preferred.provider=p.provider WHERE p.provider='youtube' "
                f'AND p.provider_id IN ({placeholders})', batch))
        return result

    @snapshot_read
    def album_alias_revision(self):
        """Append-only reconciliations invalidate derived release attribution."""
        return self.conn.execute('SELECT count(*) FROM albums WHERE canonical_album_id IS NOT NULL').fetchone()[0]

    @snapshot_read
    def album_count(self):
        """Count catalog releases, including rows without a provider ID."""
        return self.conn.execute('SELECT COUNT(*) FROM albums').fetchone()[0]

    @snapshot_read
    def album_title_rows(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT p.provider_id browse_id,a.title,a.artist FROM albums a "
            f"JOIN {PRIMARY_IDS} p ON p.album_id=a.id AND p.provider='youtube'")]

    @synchronized
    def claim_album_alias_check(self, first, second, now, *, expire_before, retry_before):
        left, right = album_catalog.lookup(self.conn, first), album_catalog.lookup(self.conn, second)
        if left is not None and left == right:
            return False
        key = (first, second)
        previous = self._alias_checks.get(key)
        if previous is not None and previous >= expire_before and previous > retry_before:
            return False
        self._alias_checks[key] = now
        self._alias_checks.move_to_end(key)
        if len(self._alias_checks) > 2048:
            self._alias_checks.popitem(last=False)
        return True

    @synchronized
    def remove_saved_album(self, browse_id, *, account_id=None) -> None:
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute('BEGIN IMMEDIATE')
            self.advance_album_revision(account_id)
            album_id = album_catalog.lookup(self.conn,browse_id)
            album_memberships.remove(self.conn, album_id, account_id)
            self.refresh_library((album_id,))

    @snapshot_read
    def get_saved_albums(self, *, account_id=None, browse_id=None) -> list[dict]:
        rows = self.conn.execute(
            f"SELECT browse_id browse, title, artist, COALESCE(year,'') year, type, thumbnail FROM {SAVED} saved "
            "WHERE (? IS NULL OR EXISTS (SELECT 1 FROM saved_album_memberships m "
            "JOIN album_provider_ids p ON p.album_id=m.album_id AND p.provider='youtube' "
            "WHERE p.provider_id=saved.browse_id AND m.account_id=?)) "
            "AND (? IS NULL OR saved.browse_id=?) "
            "ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE",
            (account_id, account_id, browse_id, browse_id),
        ).fetchall()
        return [dict(r) for r in rows]

    @snapshot_read
    def saved_album_owners(self, browse_id=None, *, browse_ids=None) -> dict:
        """Retain inactive and unknown owners in combined-library reads and mutations."""
        owners = {}
        sql = (
            "SELECT p.provider_id browse,m.account_id,i.label,i.active "
            "FROM saved_album_memberships m JOIN album_provider_ids p "
            "ON p.album_id=m.album_id AND p.provider IN ('youtube','local') "
            "LEFT JOIN accounts i ON i.id=m.account_id"
        )
        if browse_ids is not None:
            requested = tuple(dict.fromkeys(bid for bid in browse_ids if bid))
            if not requested:
                return owners
            for batch in chunked(requested):
                placeholders = in_placeholders(batch)
                for row in self.conn.execute(
                    f"{sql} WHERE p.provider_id IN ({placeholders}) ORDER BY i.label COLLATE NOCASE,m.account_id",
                    batch,
                ):
                    owners.setdefault(row['browse'], []).append({
                        'account_id': row['account_id'], 'label': row['label'], 'active': bool(row['active'])})
            return owners
        for row in self.conn.execute(
                f"{sql} WHERE (? IS NULL OR p.provider_id=?) ORDER BY i.label COLLATE NOCASE,m.account_id",
                (browse_id, browse_id)):
            owners.setdefault(row['browse'], []).append({
                'account_id': row['account_id'], 'label': row['label'], 'active': bool(row['active'])})
        return owners

    @snapshot_read
    def saved_albums_recency(self, *, include_generated=False, browse_ids=None) -> dict:
        """{browse_id: newest play ts across the album's tracks | None}. Plays come from history (a
        track's identity_key in a snapshot). LEFT JOINs throughout, so an album whose tracks aren't in
        the library (or were never played) comes back None, i.e. as cold as possible."""
        needed = (('eligible_listening_evidence', 'listening_days')
                  if include_generated else ('eligible_listening_evidence', 'listening_activity'))
        listening, names = listening_views.materialized(
            key_query='SELECT DISTINCT identity_key FROM selected WHERE identity_key IS NOT NULL',
            needed=needed,
        )
        activity = (f"SELECT identity_key,played_at at FROM {names['play_event_subjects']} UNION ALL "
                    f"SELECT identity_key,day_ts+86400 FROM {names['listening_days']}"
                    if include_generated else f"SELECT identity_key,at FROM {names['listening_activity']}")
        if browse_ids is not None:
            # Home asks about a small prepared reserve. Limit both membership
            # and listening aggregation to those releases and their recordings.
            requested = tuple(dict.fromkeys(browse_ids))
            if not requested:
                return {}

            def read():
                placeholders = in_placeholders(requested)
                return dict(self.conn.execute(
                    'WITH selected AS MATERIALIZED (SELECT p.provider_id browse_id,r.identity_key '
                    f'FROM {PRIMARY_IDS} p JOIN saved_album_memberships m ON m.album_id=p.album_id '
                    'LEFT JOIN album_tracks a ON a.album_id=p.album_id '
                    'LEFT JOIN track_sources t ON t.id=a.entry_id LEFT JOIN recordings r ON r.id=t.recording_id '
                    f"WHERE p.provider='youtube' AND p.provider_id IN ({placeholders})), "
                    f'{listening}, '
                    'recent AS (SELECT CAST(identity_key AS TEXT) identity_key,MAX(at) at FROM (' + activity + ') '
                    'GROUP BY identity_key) '
                    'SELECT s.browse_id,MAX(r.at) FROM selected s '
                    'LEFT JOIN recent r ON r.identity_key=s.identity_key GROUP BY s.browse_id', requested))
            return self._store.memoized_read(('saved-albums-recency', include_generated, requested), read)
        # Only the newest observation matters. Aggregate once, with a typed
        # key SQLite can index, rather than scan the activity view per track.
        rows = self.conn.execute(
            'WITH selected AS MATERIALIZED ('
            f'SELECT sa.browse_id AS browse,t.identity_key FROM {SAVED} sa '
            f'LEFT JOIN {TRACK_LINKS} a ON a.browse_id=sa.browse_id '
            'LEFT JOIN catalog_tracks t ON t.id=a.entry_id'
            f'), {listening}, '
            'hi AS (SELECT CAST(identity_key AS TEXT) identity_key,MAX(at) at '
            f'FROM ({activity}) GROUP BY identity_key) '
            'SELECT s.browse,MAX(hi.at) AS last FROM selected s '
            'LEFT JOIN hi ON hi.identity_key=s.identity_key '
            'GROUP BY s.browse').fetchall()
        return {r["browse"]: r["last"] for r in rows}

    # --- aggregate library facts ---
    @snapshot_read
    def album_listening_summary(self, browse_ids):
        """Track-play totals and release coverage for a familiarity indicator."""
        browse_ids = list(dict.fromkeys(browse_ids))
        if not browse_ids:
            return {}
        placeholders = in_placeholders(browse_ids)
        listening, names = listening_views.materialized(
            key_query='SELECT key FROM requested',
            needed=('eligible_listening_evidence', 'listening_days'),
        )
        rows = self.conn.execute(
            "WITH membership AS MATERIALIZED ("
            "SELECT DISTINCT p.provider_id browse,"
            "COALESCE(r.identity_key,er.identity_key,at.legacy_track_key) key,COALESCE(f.complete,0) complete "
            f"FROM album_provider_ids p JOIN {self.album_tracks_table} at ON at.album_id=p.album_id "
            f"LEFT JOIN {FETCH_STATE} f ON f.album_id=p.album_id "
            "LEFT JOIN recordings r ON r.id=at.recording_id "
            "LEFT JOIN track_sources e ON e.id=at.entry_id "
            "LEFT JOIN recordings er ON er.id=e.recording_id "
            f"WHERE p.provider='youtube' AND p.provider_id IN ({placeholders}) "
            "AND (coalesce(f.complete,0)=0 OR at.is_full=1)"
            "), requested AS MATERIALIZED (SELECT DISTINCT key FROM membership WHERE key IS NOT NULL),"
            f"{listening},"
            f"exact_days AS MATERIALIZED (SELECT CAST(pe.identity_key AS TEXT) identity_key,pe.account_id,c.day "
            f"FROM {names['play_event_subjects']} pe CROSS JOIN play_event_calendar c ON c.event_id=pe.id),"
            f"exact AS (SELECT CAST(pe.identity_key AS TEXT) identity_key,COUNT(*) n "
            f"FROM {names['play_event_subjects']} pe GROUP BY pe.identity_key),"
            f"fallback AS (SELECT CAST(d.identity_key AS TEXT) identity_key,COUNT(*) n FROM {names['listening_days']} d "
            "WHERE NOT EXISTS(SELECT 1 FROM exact_days pe "
            "WHERE pe.identity_key=d.identity_key AND pe.account_id=d.account_id AND pe.day=d.day) "
            "GROUP BY d.identity_key) "
            "SELECT m.browse,COUNT(m.key) tracks,MAX(m.complete) complete,"
            "SUM(COALESCE(e.n,0)+COALESCE(d.n,0)) plays FROM membership m "
            "LEFT JOIN exact e ON e.identity_key=m.key LEFT JOIN fallback d ON d.identity_key=m.key "
            "GROUP BY m.browse", browse_ids).fetchall()
        return {**{browse: {'plays': 0, 'tracks': 0, 'complete': False} for browse in browse_ids},
                **{row['browse']: {'plays': row['plays'], 'tracks': row['tracks'],
                                  'complete': bool(row['complete'])} for row in rows}}

    def _play_counts(self, keys):
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        listening, names = listening_views.materialized(keys)
        return dict(self.conn.execute(
            f"WITH {listening} SELECT identity_key,plays FROM {names['listening_day_counts']}", keys))

    @snapshot_read
    def collection_albums(self, *, playable_only=False):
        return library_pages.album_rows(
            self.conn, album_tracks=self.album_tracks_table, playable_only=playable_only,
        )

    @snapshot_read
    def collection_artists(self, *, playable_only=False):
        return library_pages.artist_rows(
            self.conn, album_tracks=self.album_tracks_table,
            entry_artists=self.entry_artists_table, playable_only=playable_only,
        )

    @snapshot_read
    def artist_album_inputs(self, artist, browse_id=None):
        aid = artist_catalog.lookup(self.conn,artist)
        if browse_id:
            row = self.conn.execute("SELECT artist_id FROM artist_provider_ids WHERE provider='youtube' AND provider_id=?", (browse_id,)).fetchone()
            if row:
                aid = row[0]
        if aid is None:
            return {'albums': [], 'singles': False, 'tracks': [], 'plays': {}}
        # The artist's own entries and their releases are read once and reused.
        scope = ("WITH artist_tracks AS MATERIALIZED (SELECT t.* FROM (" + EXPLICIT_TRACKS_SQL + ") t "
                 f"WHERE t.id IN (SELECT ta.entry_id FROM {self.entry_artists_table} ta WHERE ta.artist_id=?)), "
                 "album_entries AS MATERIALIZED (SELECT CAST(at.entry_id AS INTEGER) entry_id,at.album_id "
                 f"FROM {self.album_tracks_table} at WHERE at.entry_id IN (SELECT id FROM artist_tracks)) ")
        albums = self.conn.execute(scope +
                "SELECT a.id,a.title album,a.year,a.thumbnail thumb,COALESCE(p.provider_id, "
                "(SELECT MIN(provider_id) FROM album_provider_ids WHERE album_id=a.id AND provider='local')) browse, "
                "EXISTS(SELECT 1 FROM saved_album_memberships m WHERE m.album_id=a.id) saved "
                f"FROM albums a LEFT JOIN {PRIMARY_IDS} p ON p.album_id=a.id AND p.provider='youtube' "
                "WHERE EXISTS(SELECT 1 FROM album_provider_ids ids WHERE ids.album_id=a.id "
                "AND ids.provider IN ('youtube','local')) AND ("
                "a.id IN (SELECT album_id FROM album_entries) "
                "OR (EXISTS(SELECT 1 FROM saved_album_memberships m WHERE m.album_id=a.id) "
                "AND EXISTS(SELECT 1 FROM album_artists aa WHERE aa.album_id=a.id AND aa.artist_id=?)))", (aid,aid)).fetchall()
        tracks = self.conn.execute(scope +
                "SELECT at.album_id,t.identity_key,MIN(NULLIF(t.thumbnail,'')) thumb, "
                "GROUP_CONCAT(DISTINCT pt.playlist_id) pls FROM artist_tracks t "
                "LEFT JOIN album_entries at ON at.entry_id=t.id LEFT JOIN playlist_tracks pt ON pt.track_id=t.id "
                "WHERE at.album_id IS NOT NULL OR NULLIF(TRIM(t.album),'') IS NULL "
                "GROUP BY at.album_id,t.identity_key", (aid,)).fetchall()
        singles = any(row['album_id'] is None for row in tracks)
        return {'albums': [dict(row) for row in albums], 'singles': singles,
                'tracks': [dict(row) for row in tracks],
                'plays': self._play_counts(row['identity_key'] for row in tracks)}

    @synchronized
    def artist_browse_id(self, artist):
        """The unambiguous artist identity's YouTube channel/browse ID, or None."""
        aid = artist_catalog.lookup(self.conn,artist)
        r = self.conn.execute("SELECT provider_id b FROM artist_provider_ids WHERE artist_id=? AND provider='youtube'", (aid,)).fetchone()
        return r["b"] if r else None
