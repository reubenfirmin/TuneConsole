"""Listening analytics data and detached publication inputs."""
from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.db_revisions import keyed_reads
from contextlib import nullcontext

from yt_playlist.repos import listening_outputs
from yt_playlist.repos import live_group_queries, rating_actions
from yt_playlist.repos import recommendation_impressions
from yt_playlist.repos.base import Repo, synchronized, snapshot_read
from yt_playlist.repos.recording_library import ENRICHMENT_SQL, RECORDINGS_SQL as LIBRARY_RECORDINGS_SQL
from . import recommendation_file_writes
from yt_playlist.core.sql import chunked, in_placeholders

BATCH_SIZE = 256
LIKED_LIBRARY_SQL = f'''SELECT r.recording_id,r.identity_key
    FROM ({LIBRARY_RECORDINGS_SQL}) r JOIN likes l ON l.item_key=r.identity_key'''


class ListeningAnalyticsRepo(Repo):
    @synchronized
    def reserve_file(self, surface, chunk_key, integrity):
        with self.conn.atomic():
            return recommendation_file_writes.reserve(self.conn, 'listening_output_files', surface, chunk_key, integrity)

    @synchronized
    def discard_pending_files(self, identities):
        with self.conn.atomic():
            return recommendation_file_writes.discard_pending(self.conn, identities)

    def _batches(self, sql, args=()):
        if not getattr(self._store, '_read_only', False):
            raise RuntimeError('Listening analytics requires a private worker snapshot')
        with self._lock:
            check_cancellable_work()
            cursor = self.conn.execute(sql, args)
        try:
            while True:
                with self._lock:
                    check_cancellable_work()
                    rows = cursor.fetchmany(BATCH_SIZE)
                if not rows:
                    break
                yield [dict(row) for row in rows]
        finally:
            with self._lock:
                cursor.close()

    def catalog_rows(self):
        from yt_playlist.repos import genre_contract
        if not getattr(self._store, '_read_only', False):
            raise RuntimeError('Listening analytics requires a private worker snapshot')
        with self._lock:
            check_cancellable_work()
            genre = genre_contract.expression('r')
            artists = self.entry_artists_table
        # Retained provenance survives graduation into the Library. Current pool
        # membership cannot tell us where a song was originally introduced.
        return self._batches('WITH discoveries AS ('
            'SELECT s.recording_id,MIN(s.first_found_at) discovery_at '
            'FROM discovery_sources s JOIN discovery_origins o ON o.id=s.origin_id '
            "WHERE o.kind NOT IN ('spotify_export','takeout_export') GROUP BY s.recording_id) "
            f'SELECT r.identity_key,r.title,r.artist,{genre} AS genre,d.discovery_at,'
            f'(SELECT ta.artist_id FROM track_sources e JOIN {artists} ta ON ta.entry_id=e.id '
            'WHERE e.recording_id=r.id ORDER BY ta.position,e.id LIMIT 1) artist_id,'
            '(SELECT y.video_id FROM track_sources y WHERE y.recording_id=r.id AND y.video_id IS NOT NULL '
            'ORDER BY y.thumbnail IS NULL,y.video_id LIMIT 1) video_id,'
            '(SELECT y.thumbnail FROM track_sources y WHERE y.recording_id=r.id AND y.video_id IS NOT NULL '
            'AND y.thumbnail IS NOT NULL ORDER BY y.video_id LIMIT 1) thumbnail FROM recordings r '
            'LEFT JOIN discoveries d ON d.recording_id=r.id')

    def rating_actions(self, now):
        with keyed_reads(self._store, 'player_events', (rating_actions.KIND,)):
            yield from self._batches(f'SELECT a.*,r.identity_key,ir.status current_status,ir.observed_at current_at '
                f'FROM {rating_actions.VIEW} a '
                'LEFT JOIN track_sources y ON y.video_id=a.video_id '
                'LEFT JOIN recordings r ON r.id=y.recording_id '
                'LEFT JOIN item_ratings ir ON ir.account_id=a.account_id AND ir.video_id=a.video_id '
                'WHERE a.at<=? ORDER BY a.at,a.id', (now,))

    @snapshot_read
    def history_counts(self):
        plays = self.conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0]
        observations = self.conn.execute('SELECT COUNT(*) FROM listening_observations').fetchone()[0]
        return plays, observations

    @snapshot_read
    def impressions(self):
        values = recommendation_impressions.counts(self.conn, recommendation_impressions.EDITORIAL)
        return {signature: at for signature, (_, at) in values.items()}

    def plays(self, now):
        return self._batches('SELECT id,account_id,identity_key,video_id,playlist_ytm_id,played_at '
                            'FROM play_event_subjects WHERE played_at<=? ORDER BY played_at,id', (now,))

    def observations(self, now):
        # Retain dated source evidence, including generated contexts. Snapshot capture
        # times with unknown precision cannot establish a listening date.
        return self._batches("SELECT account_id,identity_key,day FROM listening_observation_subjects "
            "WHERE precision='calendar_day' AND day IS NOT NULL AND first_observed_at<=? "
            "GROUP BY account_id,identity_key,day ORDER BY day", (now,))

    def player(self, now, *, kinds):
        with keyed_reads(self._store, 'player_events', kinds):
            yield from self._batches('SELECT * FROM player_events WHERE kind IN (' +
                in_placeholders(kinds) + ') AND at<=? ORDER BY at,id', (*kinds, now))

    def feedback(self, now, *, kinds, positive, negative):
        return self._batches('SELECT item_key,CASE WHEN kind=? THEN ? ELSE ? END kind,MIN(created_at) at '
            'FROM rec_feedback WHERE kind IN (' + in_placeholders(kinds) + ') '
            'AND created_at<=? AND artist_id IS NULL GROUP BY item_key,CASE WHEN kind=? THEN ? ELSE ? END',
            (positive, positive, negative, *kinds, now, positive, positive, negative))

    @snapshot_read
    def eclecticism_likes(self, now):
        return [row[0] for row in self.conn.execute('''
            SELECT DISTINCT coalesce(c.identity_key,l.item_key)
            FROM rec_feedback l
            LEFT JOIN recordings r ON r.id=l.recording_id
                OR (l.recording_id IS NULL AND r.identity_key=l.item_key)
            LEFT JOIN recordings c ON c.id=coalesce(r.redirect_recording_id,r.id)
            WHERE l.kind='like' AND l.artist_id IS NULL AND l.created_at<=?
        ''', (now,))]

    @snapshot_read
    def eclecticism_catalog(self, keys=None):
        result = {}
        pages = [None] if keys is None else list(chunked(keys, BATCH_SIZE))
        for page in pages:
            page = page if page is not None else []
            where = f'WHERE e.identity_key IN ({in_placeholders(page)})' if keys is not None else ''
            for row in self.conn.execute(f'''
                WITH eligible AS NOT MATERIALIZED ({ENRICHMENT_SQL})
                SELECT r.identity_key,g.name genre,r.effective_duration_s duration
                FROM eligible e JOIN recordings r ON r.id=e.recording_id
                LEFT JOIN genre_catalog d ON d.key=r.effective_genre_key
                LEFT JOIN genre_catalog g ON g.key=coalesce(d.redirect_key,d.key)
                {where}
            ''', page):
                result[row['identity_key']] = dict(row)
        return result

    @snapshot_read
    def eclecticism_player(self, since, now):
        return [dict(row) for row in self.conn.execute('''
            SELECT account_id,video_id,playlist_ytm_id,kind,position,duration,
                playback_state,volume,paused,muted,tab_muted,rating_status,is_album,at
            FROM player_events INDEXED BY ix_player_event_recent
            WHERE at BETWEEN ? AND ?
              AND kind IN ('listen_start','tick','state','volume','track_exit','ended','bye')
              AND video_id IS NOT NULL
            ORDER BY at,id
        ''', (since, now))]

    @snapshot_read
    def liked_landscape(self, now):
        """Count current likes once; only Library-scoped recordings can have a current group."""
        return [tuple(row) for row in self.conn.execute(f"""
            WITH likes AS (
                SELECT DISTINCT item_key FROM rec_feedback
                WHERE kind='like' AND artist_id IS NULL AND created_at<=?
            ), library AS MATERIALIZED ({LIKED_LIBRARY_SQL})
            SELECT g.family_key,t.id,t.name,COUNT(*)
            FROM likes l
            LEFT JOIN recordings r ON r.identity_key=l.item_key
            LEFT JOIN genre_catalog d ON d.key=r.effective_genre_key
            LEFT JOIN genre_catalog g ON g.key=COALESCE(d.redirect_key,d.key)
            LEFT JOIN library s ON s.recording_id=r.id
            LEFT JOIN group_members m ON m.recording_id=s.recording_id
            LEFT JOIN taste_groups t ON t.id=m.group_id AND t.name IS NOT NULL
            GROUP BY g.family_key,t.id,t.name
        """, (now,))]

    @snapshot_read
    def liked_group_crossings(self, group_ids):
        """Shared member-weighted crossings between groups containing likes.

        Each member contributes its best supported crossing once, as defined in
        live_group_queries. Missing crossings remain unknown. The recordings
        establishing a crossing need not be liked: it describes their groups.
        """
        return [tuple(row) for row in live_group_queries._group_crossings(self.conn, group_ids=group_ids)]

    def artist_names(self):
        return {str(row['id']): row['name'] for batch in self._batches('SELECT id,name FROM artists') for row in batch}

    def mix_playlist_ids(self):
        query = "SELECT DISTINCT provider_playlist_id FROM playlist_scopes WHERE origin='tuneconsole'"
        return {row['provider_playlist_id'] for batch in self._batches(query) for row in batch}

    def video_keys(self):
        return {row['video_id']: row['identity_key'] for batch in self._batches(
            'SELECT y.video_id,r.identity_key FROM track_sources y JOIN recordings r ON r.id=y.recording_id WHERE y.video_id IS NOT NULL')
            for row in batch}

    @synchronized
    def publish_files(self, publication, durable, *, keep_previous, timezone=None, file_ids):
        with nullcontext() if self.conn.in_transaction else self.conn.atomic():
            if len(file_ids) != len(durable):
                raise ValueError('Listening files require their pending SQL identities')
            for identity, (surface, key, filename, digest, size, _) in zip(file_ids, durable):
                if identity is not None:
                    recommendation_file_writes.complete(self.conn, identity, 'listening_output_files', surface, key,
                                                         (filename, digest, size))
            identity = listening_outputs.register(self.conn, publication, durable, keep_previous=keep_previous)
            if timezone is not None:
                self.conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES ('listening_timezone',?)", (timezone,))
            return identity

    @snapshot_read
    def output_reference(self, surface, chunk_key):
        row = listening_outputs.reference(self.conn, surface, chunk_key)
        return tuple(row) if row is not None else None

    @snapshot_read
    def current_references(self):
        return listening_outputs.current_references(self.conn)

    @synchronized
    def record_impressions(self, signatures, now, *, last_shown_before):
        with self.conn.atomic(join=True):
            recommendation_impressions.advance(self.conn, recommendation_impressions.EDITORIAL, signatures, now,
                                              eligible=lambda at: at < last_shown_before)
