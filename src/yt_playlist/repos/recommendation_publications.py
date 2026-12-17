"""Current recommendation lists, ranking progress and selection queries."""
from contextlib import ExitStack
from operator import itemgetter

from yt_playlist.core import vibe_confidence
from yt_playlist.repos import recording_selection
from yt_playlist.repos.recording_library import ENRICHMENT_SQL
from yt_playlist.repos.state_document_files import PREPARATION, WORKERS
from yt_playlist.repos.recording_library import library_playback_sources_sql, local_playable_sql
from yt_playlist.repos import recommendation_pool_membership, individual_rankings
from yt_playlist.repos.catalog_query import IS_PLAYABLE_SQL, LIBRARY_RECORDINGS_SQL, playable_source_sql
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.repos import listening_views
from yt_playlist.repos.rating_queries import liked_music_selection, LIKED, RATING_JOIN
from .base import Repo, lookup_read, snapshot_read
from yt_playlist.core.sql import chunked, in_placeholders


class RecommendationPublicationsRepo(Repo):
    @snapshot_read
    def clicked_pool_header(self, surface):
        return PREPARATION.read(self.conn, 'clicked:' + surface.removeprefix('home_pool:'))

    def save_clicked_pool(self, parameters, tracks, now):
        lane = parameters['lane']
        surface = 'home_pool:' + lane
        with atomic_write(self._store):
            ids = self.recording_ids([row['key'] for row in tracks])
            rows = {ids[t['key']]: t for t in tracks if t['key'] in ids}
            if not rows:
                return False
            pool = individual_rankings.ensure(self.conn, surface, 'all', lane)
            self.conn.execute('DELETE FROM recommendation_candidates WHERE pool_id=?', (pool,))
            self.conn.executemany('''INSERT INTO recommendation_candidates
                (pool_id,recording_id,order_key,score,reason,lane,evaluated_at) VALUES (?,?,?,?,?,?,?)''',
                ((pool, rid, pos, row.get('score'), row.get('reason'), row.get('lane'), now)
                 for pos, (rid, row) in enumerate(rows.items())))
            self.conn.execute('UPDATE recommendation_pools SET eligible_count=? WHERE id=?', (len(rows), pool))
            PREPARATION.write(self.conn, 'clicked:' + lane, parameters)
            return True

    def clear_surface(self, surface):
        with atomic_write(self._store):
            for pool, in self.conn.execute('SELECT id FROM recommendation_pools WHERE surface=?', (surface,)).fetchall():
                individual_rankings.remove(self.conn, pool)
            if surface.startswith('home_pool:'):
                PREPARATION.clear(self.conn, 'clicked:' + surface.split(':')[1])

    @lookup_read
    def available(self, surface):
        return self.conn.execute('SELECT 1 FROM recommendation_pools WHERE surface=? AND eligible_count>0 LIMIT 1',
                                 (surface,)).fetchone() is not None

    @snapshot_read
    def recording_ids(self, keys):
        result = {}
        for batch in chunked(keys):
            marks = in_placeholders(batch)
            result.update(self.conn.execute(
                f'SELECT identity_key,id FROM recordings WHERE identity_key IN ({marks})', batch))
        return result

    @lookup_read
    def radio_group_pools_ready(self):
        """Check whether current likeness groups intersect the shared Radio ranks."""
        row = self.conn.execute(f'''
                SELECT CASE WHEN EXISTS (
                    SELECT 1 FROM group_members m
                    JOIN taste_groups g ON g.id=m.group_id
                    JOIN recommendation_pools s ON s.surface='radio' AND s.mode_key='all' AND s.pool_key='membership'
                    JOIN recommendation_candidates c ON c.pool_id=s.id AND c.recording_id=m.recording_id
                    WHERE g.name IS NOT NULL
                      AND m.recording_id IN (SELECT recording_id FROM ({LIBRARY_RECORDINGS_SQL}))
                ) THEN 1 WHEN EXISTS (
                    SELECT 1 FROM recommendation_pools WHERE surface='home'
                ) THEN 0 END
            ''').fetchone()
        return bool(row[0]) if row is not None and row[0] is not None else None

    @lookup_read
    def pool(self, surface, mode_key, purpose):
        row = self.conn.execute('SELECT * FROM recommendation_pools WHERE surface=? AND mode_key=? AND pool_key=?',
                                (surface, mode_key, purpose)).fetchone()
        return dict(row) if row else None

    @snapshot_read
    def page(self, surface, mode_key, purpose, *, after=-1, limit=None, band=None, genres=None,
             group_key=None):
        pool = self.pool(surface, mode_key, purpose)
        if pool is None:
            return []
        rows = recommendation_pool_membership.page(self.conn, pool['id'], after=after, limit=limit,
                                                   band=band, genres=genres, group_key=group_key)
        if rows:
            marks = in_placeholders(rows)
            keys = dict(self.conn.execute(f'SELECT id,identity_key FROM recordings WHERE id IN ({marks})',
                                          [row['recording_id'] for row in rows]))
            rows = [{**row, 'key': keys[row['recording_id']]} for row in rows]
        return rows

    @snapshot_read
    def ranking_batch(self, limit, *, allow_new_sweep=True):
        """A forward pass over changed inputs and a descending, finite catalog sweep."""
        if not 2 <= limit <= 128:
            raise ValueError('Invalid recording batch size')
        state = WORKERS.read(self.conn, 'recording_rank_progress')
        revision, before, *frontier = state or (0, 0)
        # While the sweep moves down, imports arrive above its starting point.
        # Give them a first score even if metadata preparation is far behind.
        # The shared scope below still decides which IDs can receive a rank.
        latest = frontier[0] if frontier else self.conn.execute(
            'SELECT coalesce(max(id), 0) FROM recordings').fetchone()[0]
        added = [row[0] for row in self.conn.execute(
            'SELECT id FROM recordings WHERE id>? ORDER BY id LIMIT ?', (latest, max(1, limit // 4)))]
        if added:
            latest = added[-1]
        # On first use take the latest changes. The sweep handles older imports.
        direction = 'ASC' if state else 'DESC'
        changed = self.conn.execute(f'''
            SELECT recording_id,input_revision FROM prepared_recording_inputs
            WHERE input_revision>? ORDER BY input_revision {direction} LIMIT ?''',
            (revision, limit // 2 - len(added))).fetchall()
        revision = max((row[1] for row in changed), default=revision)
        ids = set(added)
        ids.update(row[0] for row in changed if row[0] is not None)
        remaining = limit - len(ids)
        # Descending IDs let the sweep finish even if new IDs arrive on every turn.
        if before or allow_new_sweep or not state:
            sweep = self.conn.execute(f'''SELECT recording_id FROM ({ENRICHMENT_SQL})
                WHERE recording_id<? ORDER BY recording_id DESC LIMIT ?''',
                (before or 2**63 - 1, remaining + 1)).fetchall()
            before = sweep[remaining - 1][0] if len(sweep) > remaining else 0
            ids.update(row[0] for row in sweep[:remaining])
        current = {row['recording_id']: dict(row) for row in self.conn.execute(
            f'SELECT * FROM ({ENRICHMENT_SQL}) WHERE recording_id IN ({in_placeholders(ids)})', tuple(ids))}
        progress = [revision, before, latest] if before else [revision, 0]
        if not ids and not changed and (not state or state == progress):
            return {}, None, False
        return {rid: current.get(rid) for rid in sorted(ids)}, progress, bool(added or changed)

    @snapshot_read
    def ranking_counts(self):
        radio = self.pool('radio', 'all', 'membership')
        fresh = self.pool('fresh', 'all', 'fresh')
        scored = self.conn.execute('SELECT count(score) FROM recommendation_candidates WHERE pool_id=?',
                                   (fresh['id'],)).fetchone()[0] if fresh else 0
        return {'radio_candidates': radio['eligible_count'] if radio else 0, 'fresh_count': scored}

    @snapshot_read
    def vibe_index(self):
        return PREPARATION.read(self.conn, 'vibe-readiness:current')

    def save_vibe_index(self, encoded):
        with atomic_write(self._store):
            conn = self.conn
            PREPARATION.write(conn, 'vibe-readiness:current', encoded)

    @snapshot_read
    def sweep_underway(self):
        return bool((WORKERS.read(self.conn, 'recording_rank_progress') or (0, 0))[1])

    def apply_ranking_batch(self, placements, progress, now, cuts=None):
        """A restart sees either the completed changes and cursor or the preceding turn."""
        with atomic_write(self._store):
            conn = self.conn
            current = individual_rankings.current_ids(conn, {change.recording_id for changes in placements.values()
                                                            for change in changes}) if placements else set()
            for slot, changes in placements.items():
                if len(changes) > 128:
                    raise ValueError('Recommendation update exceeds its batch budget')
                if changes:
                    individual_rankings.revise(conn, *slot, changes, now, current)
            if not self.sweep_underway():
                conn.execute("""UPDATE recommendation_pools SET year_low=?,year_high=?
                    WHERE surface='home' AND mode_key='all' AND pool_key='explore'
                    AND (year_low IS NOT ? OR year_high IS NOT ?)""", (cuts or [None, None]) * 2)
            if WORKERS.read(conn, 'recording_rank_progress') != progress:
                WORKERS.write(conn, 'recording_rank_progress', progress)

    @snapshot_read
    def ranking_groups(self):
        """New groups first, then the least recently refreshed, including after restart."""
        return [row[0] for row in self.conn.execute('''
            SELECT g.external_key FROM taste_groups g
            LEFT JOIN recommendation_pools m ON m.surface='radio' AND m.pool_key='ppr' AND m.mode_key=g.external_key
            WHERE g.name IS NOT NULL
            ORDER BY (SELECT evaluated_at FROM recommendation_candidates WHERE pool_id=m.id LIMIT 1),
                     g.id''')]

    def update_group_ranking(self, group, keys, now):
        with atomic_write(self._store):
            conn = self.conn
            individual_rankings.replace_group(conn, group, keys, now)

    def revise_rankings(self, surface, mode_key, purpose, changes, *, evaluated_at):
        changes = tuple(changes)
        if len(changes) > 128:
            raise ValueError('Recommendation update exceeds its batch budget')
        if not changes:
            return
        with atomic_write(self._store):
            conn = self.conn
            current = individual_rankings.current_ids(conn, {change.recording_id for change in changes})
            individual_rankings.revise(conn, surface, mode_key, purpose, changes, evaluated_at, current)

    @snapshot_read
    def complete_rank_rows(self, slots, *, group_key=None, after=-1,
                           include_metadata=False, fresh_start=None, vibe=None, scored_only=False,
                           per_pool_limit=None):
        """Read published ranks, optionally with selection facts joined once per recording."""
        if per_pool_limit is not None and (type(per_pool_limit) is not int or per_pool_limit < 0):
            raise ValueError('Invalid per-pool limit')
        slots = tuple(slots)
        if not slots:
            return ([], {}) if include_metadata else []
        selectors = ','.join('(?,?,?,?)' for _ in slots)
        params = tuple(value for index, slot in enumerate(slots) for value in (index, *slot))
        rank_params = (after,)
        source_order = ("ROW_NUMBER() OVER (ORDER BY s.slot, m.mode_key<>'all', m.mode_key) AS source_order, "
                        if include_metadata else '')
        candidate_join = 'CROSS JOIN' if include_metadata else 'JOIN'
        with ExitStack() as scopes:
            if include_metadata and not self.conn.in_transaction:
                # Metadata and its multi-artist relation must see the same commit.
                self.conn.execute('BEGIN')
                scopes.callback(self.conn.rollback)
            members = ''
            if group_key is not None:
                if not isinstance(group_key, str) or not group_key:
                    raise ValueError('Invalid current group selection')
                # Rank rows can outlive a group move. Resolve membership at
                # selection time and exclude rows that left the Library.
                members = f'''AND c.recording_id IN (
                    SELECT gm.recording_id FROM taste_groups g
                    JOIN group_members gm ON gm.group_id=g.id
                    JOIN ({LIBRARY_RECORDINGS_SQL}) l ON l.recording_id=gm.recording_id
                    WHERE g.external_key=? AND g.name IS NOT NULL
                )'''
                rank_params += (group_key,)
            scores = ''
            ranked_source = f'pools p {candidate_join} positions c ON c.pool_id=p.pool_id'
            if scored_only:
                scores = f''', vibe_scores AS MATERIALIZED (
                    SELECT fit.recording_id, max({vibe_confidence.ranking_sql()}) AS effective_fit
                    FROM served_vibe_fits fit
                    WHERE fit.vibe=? AND fit.support>0
                    GROUP BY fit.recording_id
                )'''
                ranked_source = '''vibe_scores v CROSS JOIN pools p
                    JOIN positions c ON c.pool_id=p.pool_id AND c.recording_id=v.recording_id'''
                params += vibe
            position_cap = 'AND rank<?' if per_pool_limit is not None else ''
            if per_pool_limit is not None:
                params += (per_pool_limit,)
            params += rank_params
            pools = f'''
                WITH requested(slot,surface,mode_key,purpose) AS (
                    VALUES {selectors}
                ), pools AS MATERIALIZED (
                    SELECT {source_order}s.slot,m.mode_key,m.pool_key AS purpose,m.id AS pool_id
                    FROM requested s JOIN recommendation_pools m
                    ON m.surface=s.surface AND m.pool_key=s.purpose AND (s.mode_key IS NULL OR m.mode_key=s.mode_key)
                ){scores}, positions AS MATERIALIZED (
                    SELECT pool_id, recording_id, score, rank FROM (
                        SELECT c.pool_id, c.recording_id, c.score,
                               row_number() OVER (PARTITION BY c.pool_id ORDER BY c.order_key, c.recording_id)-1 AS rank
                        FROM (SELECT DISTINCT pool_id FROM pools) p
                        CROSS JOIN recommendation_candidates c ON c.pool_id=p.pool_id
                    ) WHERE recording_id IS NOT NULL {position_cap}
                ), ranked AS NOT MATERIALIZED (
                    SELECT p.*, c.recording_id, c.rank, c.score
                    FROM {ranked_source}
                    WHERE c.rank>? {members}
                )'''
            ranks = '''
                SELECT p.slot,p.mode_key,p.purpose,p.pool_id,
                       p.recording_id,r.identity_key AS key,p.rank,p.score
                FROM ranked p JOIN recordings r ON r.id=p.recording_id'''
            order = "ORDER BY slot, mode_key<>'all', mode_key, rank"
            if include_metadata:
                return self._ranks_with_metadata(pools, params, slots, fresh_start, vibe, scored_only)
            rows = self.conn.execute(f'{pools} {ranks} {order}', params).fetchall()
            return [dict(row) for row in rows]

    @snapshot_read
    def display(self, surface, mode_key, purpose, ranks):
        """Inspect the current positions, including unresolved historical entries."""
        if (not isinstance(ranks, (list, tuple)) or len(ranks) > 512
                or any(type(rank) is not int or rank < 0 for rank in ranks)):
            raise ValueError('Invalid bounded display ranks')
        pool = self.pool(surface, mode_key, purpose)
        if not pool or not ranks:
            return {}
        from .state_document_files import PREPARATION
        rows = self.conn.execute(f'''SELECT * FROM (
            SELECT row_number() OVER (ORDER BY order_key,recording_id)-1 AS position,
                   recording_id,raw_key,reason,lane FROM recommendation_candidates WHERE pool_id=?
            ) WHERE position IN ({in_placeholders(ranks)})''', (pool['id'], *ranks))
        result = {}
        missing = None
        for rank, recording, key, reason, lane in rows:
            if key is not None:
                if missing is None:
                    missing = PREPARATION.read(self.conn, f"unresolved:{pool['id']}") or {}
                result[rank] = {'owner': ['unresolved', key], 'reason': 'missing_recording'}
                if key in missing:
                    result[rank]['unresolved_candidate'] = missing[key]
            elif reason or lane:
                result[rank] = {'owner': ['recording', recording]}
                if reason:
                    result[rank]['reason'] = reason
                if lane:
                    result[rank]['lane'] = lane
        return result

    @snapshot_read
    def explanations(self, pairs):
        """Selections can outlive their position. Only match the captured song and list."""
        if not pairs:
            return {}
        values = ','.join('(?,?)' for _ in pairs)
        rows = self.conn.execute(f'''WITH wanted(pool_id,recording_id) AS (VALUES {values})
            SELECT c.pool_id,c.recording_id,c.reason,c.lane FROM wanted w
            CROSS JOIN recommendation_candidates c USING(pool_id,recording_id)
            WHERE c.reason IS NOT NULL OR c.lane IS NOT NULL''', tuple(i for pair in pairs for i in pair))
        return {(pool, recording): (reason, lane) for pool, recording, reason, lane in rows}

    @lookup_read
    def selections(self, surface, purpose):
        rows = self.conn.execute('SELECT mode_key,id,eligible_count FROM recommendation_pools '
            'WHERE surface=? AND pool_key=? ORDER BY mode_key LIMIT 513', (surface, purpose)).fetchall()
        if len(rows) > 512:
            raise WorkBudgetExceeded('Recommendation selection headers exceed their read budget')
        return [dict(row) for row in rows]

    @snapshot_read
    def vibe_reserve_page(self, surface, lane, offset, limit):
        """Read only credits and genre until the artist reserve is full."""
        pool = self.pool(surface, '', lane)
        if not pool:
            return []
        return [dict(row) for row in self.conn.execute(f'''
            SELECT r.identity_key AS key,r.effective_artist AS artist,c.score,
                   COALESCE(g.name,r.effective_unresolved_genre) AS genre
            FROM recommendation_candidates c
            CROSS JOIN recordings r ON r.id=c.recording_id
            CROSS JOIN ({ENRICHMENT_SQL}) e ON e.recording_id=r.id
            LEFT JOIN genre_catalog d ON d.key=r.effective_genre_key
            LEFT JOIN genre_catalog g ON g.key=COALESCE(d.redirect_key,r.effective_genre_key)
            WHERE c.pool_id=? AND e.in_library=?
              AND EXISTS (SELECT 1 FROM track_sources s WHERE s.recording_id=r.id AND {playable_source_sql('s')})
            ORDER BY c.order_key,coalesce(c.score,0) DESC,c.recording_id LIMIT ? OFFSET ?''',
            (pool['id'], lane != 'fresh', limit, offset))]

    @snapshot_read
    def home_genre_candidates(self):
        """Read one artist and current genre per playable recording in the published Home pools."""
        library = library_playback_sources_sql()
        return [dict(row) for row in self.conn.execute(f'''
            WITH members AS MATERIALIZED (
                SELECT DISTINCT recording_id
                FROM recommendation_candidates
                WHERE pool_id IN (
                    SELECT id FROM recommendation_pools WHERE surface='home'
                )
            ), library AS ({library})
            SELECT track.artist, (
                SELECT genre FROM catalog_tracks
                WHERE recording_id=members.recording_id AND genre<>''
                ORDER BY id DESC LIMIT 1
            ) AS genre
            FROM members
            JOIN catalog_tracks track ON track.id=COALESCE(
                (SELECT l.id FROM library l WHERE l.recording_id=members.recording_id
                 ORDER BY l.video_id IS NULL,l.id LIMIT 1),
                (SELECT d.id FROM discovered_tracks d
                 WHERE d.recording_id=members.recording_id AND {IS_PLAYABLE_SQL})
            )
        ''')]

    @snapshot_read
    def recording_metadata_rows(self, surface, *, after=0, limit=128, mode_key=None):
        """Current metadata for distinct selected recordings, without pool copies.

        The recording index drives the keyset seek. The reverse candidate and
        selection indexes test membership without collecting a Python key set.
        Explanation files, scores and musical histories are not needed here.
        """
        if (type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 512
                or mode_key is not None and not isinstance(mode_key, str)):
            raise ValueError('Invalid bounded recommendation metadata page')
        mode_clause = ' AND m.mode_key=?' if mode_key is not None else ''
        rows = self.conn.execute('SELECT r.id,r.identity_key FROM recordings r WHERE r.id>? AND EXISTS('
            'SELECT 1 FROM recommendation_candidates c JOIN recommendation_pools m ON m.id=c.pool_id '
            'WHERE c.recording_id=r.id AND m.surface=?' + mode_clause + ') '
            'ORDER BY r.id LIMIT ?', (after, surface,
                                     *((mode_key,) if mode_key is not None else ()), limit)).fetchall()
        return [dict(row) for row in rows]

    @snapshot_read
    def ranks(self, surface, mode_key, purpose, keys):
        """Resolve a bounded lookahead against its complete PPR/score ranking."""
        if (not isinstance(keys, (list, tuple)) or len(keys) > 512
                or any(not isinstance(key, str) or not key for key in keys)):
            raise ValueError('Invalid bounded recommendation rank lookup')
        pool = self.pool(surface, mode_key, purpose)
        if pool is None or not keys:
            return {}
        marks = in_placeholders(keys)
        return {row['key']: dict(row) for row in self.conn.execute(
            'SELECT r.identity_key AS key,c.rank,c.score FROM recordings r '
            'JOIN resolved_recommendation_candidates c ON c.recording_id=r.id '
            f'WHERE c.pool_id=? AND r.identity_key IN ({marks})', (pool['id'], *keys))}

    @snapshot_read
    def band_page(self, surface, mode_key, purpose, *, after=None, limit=128, band=None):
        """Traverse band/genre headings without restoring their member arrays."""
        if (type(limit) is not int or not 1 <= limit <= 512 or after is not None and
                (not isinstance(after, (list, tuple)) or len(after) != 2 or type(after[0]) is not int
                 or not 0 <= after[0] <= 50 or not isinstance(after[1], str))):
            raise ValueError('Invalid bounded radio band page')
        if band is not None and (type(band) is not int or not 0 <= band <= 50):
            raise ValueError('Invalid radio intensity band')
        pool = self.pool(surface, mode_key, purpose)
        if pool is None:
            return []
        predicate = ' AND (intensity_band,genre_key)>(?,?)' if after is not None else ''
        predicate += ' AND intensity_band=?' if band is not None else ''
        return [dict(row) for row in self.conn.execute(
            'SELECT DISTINCT intensity_band,genre_key FROM recommendation_candidates '
            'WHERE pool_id=? AND intensity_band IS NOT NULL' + predicate + ' ORDER BY intensity_band,genre_key LIMIT ?',
            (pool['id'], *(after or ()), *((band,) if band is not None else ()), limit))]

    @snapshot_read
    def intensity_bands(self, surface, mode_key, purpose):
        pool = self.pool(surface, mode_key, purpose)
        if pool is None:
            return []
        return [row[0] for row in self.conn.execute('SELECT DISTINCT intensity_band '
            'FROM recommendation_candidates WHERE pool_id=? AND intensity_band IS NOT NULL '
            'ORDER BY intensity_band LIMIT 51', (pool['id'],))]

    @snapshot_read
    def intensity_headings(self, surface):
        """Read the immutable band/genre headings for all published Radio styles."""
        rows = self.conn.execute(
            'SELECT DISTINCT m.mode_key,b.intensity_band,b.genre_key FROM recommendation_pools m '
            'JOIN recommendation_candidates b ON b.pool_id=m.id WHERE m.surface=? '
            "AND m.pool_key='membership' AND b.intensity_band IS NOT NULL "
            'ORDER BY m.mode_key,b.intensity_band,b.genre_key', (surface,))
        headings = {}
        for mode, band, genre in rows:
            headings.setdefault(mode, {}).setdefault(band, []).append(genre)
        return headings

    @snapshot_read
    def candidate_rows(self, surface, selections, *, limit=None,
                       band=None, genres=None, group_key=None):
        """Capture selected pool owners and rank rows without catalog composition."""
        if len(selections) > 16:
            raise ValueError('Candidate batch exceeds 16 pages')
        pages = []
        for mode_key, purpose, after in selections:
            pool = self.pool(surface, mode_key, purpose)
            rows = (self.page(surface, mode_key, purpose, after=after,
                             limit=limit, band=band, genres=genres,
                             group_key=group_key)
                    if pool else [])
            pages.append((mode_key, purpose, pool, rows))
        return pages

    @snapshot_read
    def candidate_play_counts(self, keys):
        """Count eligible listening days only for the requested recordings."""
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        inputs, names = listening_views.materialized(keys)
        return dict(self.conn.execute('WITH ' + inputs +
            ' SELECT identity_key,plays FROM ' + names['listening_day_counts'], keys))

    @snapshot_read
    def group_mix_rows(self, slots, group_key):
        """Use the published order directly for members of one current Library group.

        Relative order is enough to pick a mix. Only the chosen tracks need their
        absolute positions, which include candidates outside this group.
        """
        selectors = ','.join('(?,?,?,?)' for _ in slots)
        params = tuple(value for index, slot in enumerate(slots) for value in (index, *slot))
        pools = f'''
            WITH requested(slot,surface,mode_key,purpose) AS (VALUES {selectors}),
            ranked AS MATERIALIZED (
                SELECT s.slot,p.id AS pool_id,c.recording_id,c.order_key AS rank,c.score
                FROM taste_groups g
                CROSS JOIN group_members gm ON gm.group_id=g.id
                CROSS JOIN ({LIBRARY_RECORDINGS_SQL}) l ON l.recording_id=gm.recording_id
                CROSS JOIN requested s
                JOIN recommendation_pools p ON p.surface=s.surface AND p.mode_key=s.mode_key
                    AND p.pool_key=s.purpose
                CROSS JOIN recommendation_candidates c ON c.pool_id=p.id AND c.recording_id=gm.recording_id
                WHERE g.external_key=? AND g.name IS NOT NULL
            )'''
        return self._ranks_with_metadata(pools, (*params, group_key), slots, None, None, False)

    @snapshot_read
    def selected_group_rows(self, slot, recordings):
        """Count predecessors on the order index for just the rotated card.

        The published order breaks ties by recording ID. Unresolved entries
        have a NULL ID and occupy positions before resolved ties.
        """
        if not recordings:
            return {}
        rows = self.conn.execute(f'''
            SELECT c.recording_id,c.pool_id,c.score,
                (SELECT count(*) FROM recommendation_candidates a
                 WHERE a.pool_id=c.pool_id AND a.order_key<c.order_key) +
                (SELECT count(*) FROM recommendation_candidates a
                 WHERE a.pool_id=c.pool_id AND a.order_key=c.order_key
                   AND (a.recording_id IS NULL OR a.recording_id<c.recording_id)) AS rank
            FROM recommendation_pools p
            CROSS JOIN recommendation_candidates c ON c.pool_id=p.id
            WHERE p.surface=? AND p.mode_key=? AND p.pool_key=?
              AND c.recording_id IN ({in_placeholders(recordings)})''', (*slot, *recordings))
        return {row['recording_id']: row for row in rows}

    def _ranks_with_metadata(self, pools, params, slots, fresh_start, vibe, scored_only):
        # Each library lane keeps its own rank. Fresh uses the first source
        # that ranks a recording, in the same order the Fresh picker consumes.
        lane_count = len(slots) if fresh_start is None else fresh_start + 1
        lane = 'slot' if fresh_start is None else f'MIN(slot, {fresh_start})'
        metadata_columns = ('recording_id', 'key', 'artist', 'album', 'genre',
                            'duration', 'year', '_radio_fresh', 'primary_credit')
        if vibe:
            metadata_columns += ('vibe_fit', 'orig_title', 'artist_browse_id')
        rank_columns = []
        rank_joins = []
        rank_offsets = []
        rank_sources = []
        for index in range(lane_count):
            pool, rank = f'p{index}', f'c{index}'
            offset = len(metadata_columns) + len(rank_columns)
            _, mode, _ = slots[index]
            # Pinned slots already supply their source. The combined Fresh lane
            # may choose a different slot or mode for each recording.
            if index != fresh_start and type(mode) is str:
                source = (index, mode)
                for field in ('pool_id', 'rank', 'score'):
                    alias = f'{field}_{index}'
                    rank_sources.append(f'MAX({field}) FILTER (WHERE slot={index}) AS {alias}')
                    rank_columns.append(f'q.{alias}')
            else:
                source = None
                rank_sources.append(f'MIN(source_order) FILTER (WHERE {lane}={index}) AS source_{index}')
                rank_columns.extend((f'{pool}.pool_id', f'{rank}.rank', f'{rank}.score',
                                     f'{pool}.slot', f'{pool}.mode_key'))
                rank_joins.append(f'LEFT JOIN pools {pool} ON {pool}.source_order=q.source_{index}')
                rank_joins.append(f'LEFT JOIN positions {rank} '
                                  f'ON {rank}.pool_id={pool}.pool_id AND {rank}.recording_id=q.recording_id')
            rank_offsets.append((offset, source))
        ranked_recordings = f'''{pools},
            recording_ranks AS MATERIALIZED (
                SELECT recording_id, {', '.join(rank_sources)}
                FROM ranked GROUP BY recording_id
            )'''
        use_cached = not vibe
        has_local = use_cached and self.conn.execute(
            f'SELECT 1 FROM track_sources s WHERE {local_playable_sql("s")} LIMIT 1').fetchone() is not None
        # The compact partial index covers YouTube sources. A local-only recording can
        # qualify without a YouTube source, so mixed reads must also see the base rows.
        covering_index = f'INDEXED BY {recording_selection.MIX_RECORDING_INDEX}' if use_cached and not has_local else ''
        playable = ''
        if use_cached:
            # The recording already carries the ordinary YouTube source facts. Only
            # recordings with an explicit mix context need the alternate order.
            ranked_recordings += f''',
                marked_recordings AS MATERIALIZED (
                    SELECT DISTINCT recording_id FROM track_sources
                    INDEXED BY {recording_selection.MARKED_MIX_SOURCE_INDEX}
                    WHERE mix_context IS NOT NULL
                ), mix_sources AS MATERIALIZED (
                    SELECT s.recording_id,s.effective_album,s.effective_duration_s,s.effective_mb_year,
                           ROW_NUMBER() OVER (PARTITION BY s.recording_id
                               ORDER BY {recording_selection.PLAYBACK_SOURCE_ORDER}) AS choice
                    FROM marked_recordings marked
                    CROSS JOIN track_sources s ON s.recording_id=marked.recording_id
                    WHERE {recording_selection.PLAYABLE_SOURCE}
                )'''
            source_joins = '''LEFT JOIN mix_sources playback
                ON playback.recording_id=r.id AND playback.choice=1'''
            playable = 'AND r.has_playable_source'
        if has_local:
            ranked_recordings += f''', local_sources AS MATERIALIZED (
                    SELECT MIN(s.id) AS id,s.recording_id
                    FROM track_sources s INDEXED BY ix_track_source_local_id
                    WHERE {local_playable_sql('s')} GROUP BY +s.recording_id
                )'''
            source_joins += ''' LEFT JOIN local_sources available_local ON available_local.recording_id=r.id
                LEFT JOIN track_sources local ON local.id=available_local.id AND NOT r.has_playable_source'''
            playable = 'AND (r.has_playable_source OR local.id IS NOT NULL)'
        elif not use_cached:
            source_joins = f'''JOIN track_sources playback ON playback.id=(
                SELECT s.id FROM track_sources s WHERE s.recording_id=r.id
                AND (({recording_selection.PLAYABLE_SOURCE}) OR ({local_playable_sql('s')}))
                ORDER BY s.video_id IS NULL,{recording_selection.PLAYBACK_SOURCE_ORDER} LIMIT 1)'''
        source_columns = ('effective_album', 'effective_duration_s', 'effective_mb_year')
        local_column = lambda column: f'WHEN local.id IS NOT NULL THEN local.{column} ' if has_local else ''
        album, duration, year = (
            f'CASE {local_column(column)}'
            f'WHEN playback.recording_id IS NULL THEN r.{column} ELSE playback.{column} END'
            if use_cached else f'playback.{column}' for column in source_columns)
        lane_columns = ', '.join(rank_columns)
        lane_joins = ' '.join(rank_joins)
        vibe_column = vibe_join = ''
        edit_columns = ''
        if vibe:
            edit_columns = 'playback.effective_orig_title,playback.effective_artist_browse_id,'
        if scored_only:
            vibe_column = 'v.effective_fit,'
            vibe_join = 'JOIN vibe_scores v ON v.recording_id=q.recording_id'
        elif vibe:
            ranked_recordings += f''', vibe_scores AS MATERIALIZED (
                SELECT q.recording_id, max({vibe_confidence.ranking_sql()}) AS score
                FROM served_vibe_fits fit JOIN recording_ranks q ON q.recording_id=fit.recording_id
                WHERE fit.vibe=? AND fit.support>0
                GROUP BY q.recording_id
            )'''
            params += vibe
            vibe_column = 'v.score,'
            vibe_join = 'LEFT JOIN vibe_scores v ON v.recording_id=r.id'
        query = f'''{ranked_recordings}
            SELECT r.id,r.identity_key,r.effective_artist,{album},
                   COALESCE(g.name,r.effective_unresolved_genre),{duration},
                   {year},r.is_discovery AND NOT r.has_eligible_listen,
                   r.primary_credit_artist_id,{vibe_column}{edit_columns}{lane_columns}
            FROM recording_ranks q CROSS JOIN recordings r {covering_index} ON r.id=q.recording_id
            {source_joins}
            LEFT JOIN genre_catalog gd ON gd.key=r.effective_genre_key
            LEFT JOIN genre_catalog g ON g.key=COALESCE(gd.redirect_key,r.effective_genre_key)
            {vibe_join}
            {lane_joins}
            WHERE r.redirect_recording_id IS NULL {playable}
              AND (r.has_saved_source OR r.has_eligible_listen OR r.in_collection_album OR r.is_discovery)
        '''
        rows = self.conn.execute(query, params)
        rows.row_factory = None
        ranks_by_slot = [[] for _ in slots]
        facts = {}
        for row in rows.fetchall():
            recording_id = row[0]
            facts[recording_id] = dict(zip(metadata_columns, row))
            for offset, source in rank_offsets:
                if (pool_id := row[offset]) is not None:
                    slot, mode = source if source is not None else row[offset + 3:offset + 5]
                    ranks_by_slot[slot].append((mode, pool_id, row[offset + 1],
                                                row[offset + 2], recording_id))
        if facts:
            for batch in chunked(tuple(facts)):
                marks = in_placeholders(batch)
                credits = self.conn.execute(
                    f'SELECT recording_id,artist_id FROM recording_additional_artists WHERE recording_id IN ({marks})',
                    batch)
                credits.row_factory = None
                for recording_id, artist_id in credits.fetchall():
                    facts[recording_id].setdefault('additional_credits', []).append(artist_id)
        rank_key = itemgetter(2, 4)
        for slot, ranks in zip(slots, ranks_by_slot, strict=True):
            if slot[1] is None:
                ranks.sort(key=lambda row: (row[0] != 'all', row[0], row[2]))
            else:
                ranks.sort(key=rank_key)
        return ranks_by_slot, facts

    @snapshot_read
    def radio_display_details(self, source_ids):
        """Load display fields only for the playable sources chosen for the shortlist."""
        ids = tuple(dict.fromkeys(source_ids))
        if not ids:
            return {}
        rows = self.conn.execute(f'''
            SELECT t.id,t.title,t.album,t.mb_year AS year,
                   CASE WHEN t.thumbnail IS NOT NULL AND t.thumbnail<>''
                             AND t.thumbnail NOT LIKE '%cover_track_default%'
                             AND t.thumbnail NOT LIKE '%cover_album_default%'
                        THEN t.thumbnail
                        ELSE COALESCE((SELECT s.effective_thumbnail FROM track_sources s
                                       WHERE s.recording_id=t.recording_id
                                         AND s.effective_thumbnail IS NOT NULL
                                         AND s.effective_thumbnail<>''
                                         AND s.effective_thumbnail NOT LIKE '%cover_track_default%'
                                         AND s.effective_thumbnail NOT LIKE '%cover_album_default%'
                                       ORDER BY (s.source_type<>'youtube'), s.id LIMIT 1),
                                      t.thumbnail) END AS thumbnail
            FROM catalog_tracks t WHERE t.id IN ({in_placeholders(ids)})
        ''', ids)
        return {row['id']: row for row in rows}

    @snapshot_read
    def candidate_details(self, videos):
        videos = tuple(dict.fromkeys(videos))
        if not videos:
            return {}
        placeholders = in_placeholders(videos)
        rows = self._candidate_details('t.duration_s AS duration,t.orig_title,t.artist_browse_id',
                                      f'WHERE t.video_id IN ({placeholders})', videos)
        return {row['video_id']: dict(row) for row in rows}

    @lookup_read
    def mix_playback_details(self, recordings):
        recordings = tuple(dict.fromkeys(recordings))
        if not recordings:
            return {}
        placeholders = ','.join('(?)' for _ in recordings)
        sources = f'''WITH requested(recording_id) AS (VALUES {placeholders}), ranked AS (
            SELECT q.recording_id,s.id,ROW_NUMBER() OVER (PARTITION BY q.recording_id
                ORDER BY s.video_id IS NULL,{recording_selection.PLAYBACK_SOURCE_ORDER}) AS position
            FROM requested q JOIN recordings r ON r.id=q.recording_id
            JOIN track_sources s ON s.recording_id=COALESCE(r.redirect_recording_id,r.id)
            WHERE ({recording_selection.PLAYABLE_SOURCE}) OR ({local_playable_sql('s')})
        ), chosen AS (SELECT recording_id,id FROM ranked WHERE position=1)'''
        rows = self._candidate_details(
            'chosen.recording_id,t.identity_key AS key,source.local_id,t.title,t.artist,t.album,'
            't.thumbnail,t.duration_s AS duration,t.orig_title,t.artist_browse_id',
            'JOIN chosen ON chosen.id=t.id JOIN track_sources source ON source.id=t.id',
            (), cte=sources, cte_params=recordings)
        details = {}
        for row in rows:
            track = dict(row)
            details[track['recording_id']] = track
        return details

    def _candidate_details(self, projection, source_filter, params, *, cte='', cte_params=()):
        with liked_music_selection(self._store) as (ratings, rating_params):
            cte = f'{cte}, {ratings}' if cte else f'WITH {ratings}'
            return self.conn.execute(
                f'{cte} SELECT t.video_id,{projection},t.album_browse_id,t.bpm,t.danceability,'
                f't.available,{LIKED} AS liked FROM catalog_tracks t {RATING_JOIN} '
                f'{source_filter}', (*cte_params, *rating_params, *params)).fetchall()

    @snapshot_read
    def selected_rows(self, surface, selections):
        """Capture exact bounded selections from committed rank pools."""
        if len(selections) > 16 or any(len(keys) > 512 for _, _, keys in selections):
            raise ValueError('Candidate selection exceeds its read budget')
        pages = []
        for mode, purpose, keys in selections:
            pool = self.pool(surface, mode, purpose)
            rows = []
            if pool and keys:
                marks = in_placeholders(keys)
                rows = [dict(row) for row in self.conn.execute(
                    'SELECT r.identity_key AS key,c.recording_id,c.rank,c.score FROM resolved_recommendation_candidates c '
                    'JOIN recordings r ON r.id=c.recording_id '
                    f'WHERE c.pool_id=? AND r.identity_key IN ({marks}) ORDER BY c.rank', (pool['id'], *keys))]
            pages.append((mode, purpose, pool, rows))
        return pages
