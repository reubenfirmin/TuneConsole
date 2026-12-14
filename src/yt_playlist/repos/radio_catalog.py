"""Bounded catalog pages and YouTube source metadata for Radio sessions."""
import json
from datetime import date, timedelta

from yt_playlist.repos import graph_gap, listening_views, recording_library
from yt_playlist.core.listening_calendar import day_at
from yt_playlist.core.audio_vibe_contract import INTENSITY_CHANNELS, INTENSITY_ENERGIZE, INTENSITY_RELEASE
from yt_playlist.core import vibe_confidence
from yt_playlist.repos.catalog_query import (
    playable_source_sql, playable_tracks_sql,
    ENRICHMENT_RECORDINGS_SQL, PLAYABLE_LIBRARY_SQL,
)
from yt_playlist.repos.recording_library import RECORDINGS_SQL as LIBRARY_RECORDINGS_SQL
from yt_playlist.repos.rating_queries import LIKED, RATING_CTE, RATING_JOIN, rating_cte
from yt_playlist.repos.album_navigation import track_album_browse_ids
from yt_playlist.repos.base import Repo, lookup_read
from yt_playlist.core.sql import in_placeholders

_METADATA = ('t.id,t.recording_id,t.identity_key AS key,t.video_id,audio.local_id,'
             't.title,t.artist,t.album,t.album_browse_id,t.thumbnail,'
             't.duration_s AS duration,t.genre,t.mb_year AS year,'
             "CASE WHEN audio.source_type='local' THEN audio.available*audio.local_present ELSE t.available END AS available,"
             't.bpm,t.danceability')
_DETAILS = _METADATA + f",COALESCE(p.plays,0) AS plays,{LIKED} AS liked,COALESCE(rr.status,'INDIFFERENT') AS rating_status"
_RANKED = (_DETAILS + ','
    f'NOT EXISTS(SELECT 1 FROM ({LIBRARY_RECORDINGS_SQL}) l WHERE l.recording_id=t.recording_id) '
    'AS _radio_fresh')
_AUDIO_JOIN = ' JOIN track_sources audio ON audio.id=t.id '
_CATALOG = ' FROM catalog_tracks t ' + _AUDIO_JOIN + RATING_JOIN + 'LEFT JOIN listening_day_counts p ON p.identity_key=t.identity_key '
_PLAYABLE = f" AND {playable_source_sql('audio')} "
_OWNED = '(r.has_saved_source OR r.has_eligible_listen OR r.in_collection_album)'
_PLAYABLE_DISCOVERY = playable_tracks_sql(
    'SELECT t.* FROM catalog_tracks t '
    f'JOIN ({ENRICHMENT_RECORDINGS_SQL}) e ON e.recording_id=t.recording_id '
    'WHERE e.in_discovery=1 AND e.in_library=0')
_PLAYABLE_GAPS = playable_tracks_sql(
    'SELECT t.* FROM catalog_tracks t JOIN gaps g ON g.recording_id=t.recording_id')
_CURRENT_GROUP_MEMBERS = f'''
    SELECT g.external_key AS mode_key,m.recording_id
    FROM ({LIBRARY_RECORDINGS_SQL}) l
    JOIN group_members m ON m.recording_id=l.recording_id
    JOIN taste_groups g ON g.id=m.group_id
    WHERE g.name IS NOT NULL
'''
_STARTER_SOURCES = f'''
    SELECT q.recording_id,COALESCE(MIN(s.id) FILTER (WHERE s.playback_preferred=1),
        MIN(s.id) FILTER (WHERE s.library_origin IS NOT NULL),MIN(s.id)) AS entry_id
    FROM subjects q CROSS JOIN track_sources s ON s.recording_id=q.recording_id
    WHERE {playable_source_sql('s')}
      AND (s.effective_duration_s IS NULL OR s.effective_duration_s<=:maximum)
    GROUP BY q.recording_id
'''
_LISTENING_CANDIDATES = '''
    listening AS (
        SELECT q.id,e.played_at AS started FROM subjects q CROSS JOIN play_events e ON e.recording_id=q.id
        UNION ALL SELECT q.id,NULL FROM subjects q CROSS JOIN listening_observations e ON e.recording_id=q.id
        UNION ALL SELECT q.id,NULL FROM subjects q CROSS JOIN play_events e
              ON e.recording_id IS NULL AND e.unresolved_subject_key=q.identity_key
        UNION ALL SELECT q.id,NULL FROM subjects q CROSS JOIN listening_observations e
              ON e.recording_id IS NULL AND e.unresolved_subject_key=q.identity_key
        UNION ALL SELECT q.id,e.at FROM subjects q CROSS JOIN rec_response_events e
              ON e.identity_key=q.identity_key AND e.kind IN ('start','play')
    ), heard AS MATERIALIZED (
        SELECT id,MAX(started) AS last_started FROM listening GROUP BY id
    )
'''
# Look up each subject by identity. SQLite can otherwise choose the live-policy
# index and scan its live entries again for every subject.
_OFFERED_CANDIDATES = '''
    offered AS (
        SELECT q.id,MAX(i.served_at) AS last_offered FROM subjects q
        CROSS JOIN rec_served_impressions i INDEXED BY ix_rec_served_key_at
          ON i.identity_key=q.identity_key
        WHERE i.surface IN ('radio_seed','radio_directions')
          AND i.policy_kind='live'
        GROUP BY q.id
    )
'''


class RadioCatalogRepo(Repo):
    @lookup_read
    def gap_discovery_tracks(self, *, excluded=(), limit=96):
        """Rotate unowned playable discoveries that still need a first sample."""
        if type(limit) is not int or not 1 <= limit <= 96:
            raise ValueError('Invalid gap lookahead limit')
        return [dict(row) for row in self.conn.execute(f'''
            SELECT t.id,t.recording_id,t.identity_key AS key,t.video_id,t.title,t.artist,
                   t.album,t.album_browse_id,t.thumbnail,t.duration_s AS duration,
                   t.genre,t.mb_year AS year
            FROM ({_PLAYABLE_DISCOVERY}) t
            WHERE t.identity_key NOT IN (SELECT value FROM json_each(:excluded))
              AND NOT EXISTS (SELECT 1 FROM sample_attributes s
                              WHERE s.recording_id=t.recording_id AND s.file_status='ready')
            ORDER BY (SELECT count(*) FROM radio_queue_items q WHERE q.recording_id=t.recording_id),
                     (SELECT discovery_offered_count FROM recordings r WHERE r.id=t.recording_id),
                     t.recording_id
            LIMIT :limit
        ''', {'excluded': json.dumps(list(excluded)), 'limit': limit})]

    @lookup_read
    def gap_library_tracks(self, *, excluded=(), limit=96):
        """Rotate playable Library tracks left outside the current graph or groups.

        The all-recording rank pool does contain these tracks, but ordinary
        Radio reads intersect that pool with group membership. Existing queue
        history gives the least-offered gap another chance without a new ledger.
        """
        if type(limit) is not int or not 1 <= limit <= 96:
            raise ValueError('Invalid gap lookahead limit')
        return [dict(row) for row in self.conn.execute(f'''
            WITH scope AS MATERIALIZED ({LIBRARY_RECORDINGS_SQL}),
                 members AS MATERIALIZED ({graph_gap.members_sql(self.conn)}),
                 connected AS MATERIALIZED ({graph_gap.endpoints_sql()}),
                 gaps AS MATERIALIZED (
                     SELECT l.recording_id FROM scope l
                     LEFT JOIN members m ON m.recording_id=l.recording_id
                     LEFT JOIN connected c ON c.recording_id=l.recording_id
                     WHERE m.recording_id IS NULL
                        OR ({graph_gap.ready_sql(self.conn)} AND c.recording_id IS NULL)
                 )
            SELECT t.id,t.recording_id,t.identity_key AS key,t.video_id,t.title,t.artist,
                   t.album,t.album_browse_id,t.thumbnail,t.duration_s AS duration,
                   t.genre,t.mb_year AS year
            FROM ({_PLAYABLE_GAPS}) t
            WHERE t.identity_key NOT IN (SELECT value FROM json_each(:excluded))
            ORDER BY EXISTS (SELECT 1 FROM sample_attributes s
                             WHERE s.recording_id=t.recording_id AND s.file_status='ready'),
                     (SELECT count(*) FROM radio_queue_items q WHERE q.recording_id=t.recording_id),
                     t.recording_id
            LIMIT :limit
        ''', {'excluded': json.dumps(list(excluded)), 'limit': limit})]

    @lookup_read
    def membership_scores(self, keys):
        """Look up selected recordings directly, without ranking the catalog."""
        if not keys:
            return {}
        return dict(self.conn.execute(f'''
            SELECT r.identity_key,c.score FROM recommendation_pools s
            CROSS JOIN recordings r
            JOIN recommendation_candidates c ON c.pool_id=s.id AND c.recording_id=r.id
            WHERE s.surface='radio' AND s.mode_key='all' AND s.pool_key='membership'
              AND r.identity_key IN ({in_placeholders(keys)})''', tuple(keys)))

    @lookup_read
    def withdrawn(self, keys):
        """Check just the cached choices that could be offered again."""
        if not keys:
            return set()
        available = self.conn.execute(f'''
            SELECT q.identity_key FROM ({ENRICHMENT_RECORDINGS_SQL}) q
            WHERE q.identity_key IN ({in_placeholders(keys)})
              AND EXISTS (SELECT 1 FROM track_sources s
                          WHERE s.recording_id=q.recording_id AND {playable_source_sql('s')})''', tuple(keys))
        return keys.difference(row[0] for row in available)

    @lookup_read
    def grouped_pool_counts(self, *, home=False):
        surface = 'home' if home else 'radio'
        purposes = "('wheelhouse','explore','comfort','fresh')" if home else "('membership')"
        count = 'COUNT(DISTINCT m.recording_id)' if home else 'COUNT(*)'
        return dict(self.conn.execute(f'''
            WITH members AS ({_CURRENT_GROUP_MEMBERS})
            SELECT m.mode_key,{count}
            FROM recommendation_pools s
            CROSS JOIN members m
            CROSS JOIN recommendation_candidates c ON c.pool_id=s.id AND c.recording_id=m.recording_id
            WHERE s.surface=:surface
              AND s.mode_key='all' AND s.pool_key IN {purposes}
            GROUP BY m.mode_key
        ''', {'surface': surface}))

    @lookup_read
    def grouped_intensity_headings(self):
        rows = self.conn.execute(f'''
            WITH members AS ({_CURRENT_GROUP_MEMBERS})
            SELECT DISTINCT m.mode_key,c.intensity_band,c.genre_key
            FROM recommendation_pools s
            CROSS JOIN members m
            CROSS JOIN recommendation_candidates c ON c.pool_id=s.id AND c.recording_id=m.recording_id
            WHERE s.surface='radio'
              AND s.mode_key='all' AND s.pool_key='membership' AND c.intensity_band IS NOT NULL
            ORDER BY m.mode_key,c.intensity_band,c.genre_key
        ''')
        headings = {}
        for mode, band, genre in rows:
            headings.setdefault(mode, {}).setdefault(band, []).append(genre)
        return headings

    @lookup_read
    def tuning_ranks(self, surface, purpose, *, intensity=None, fresh_surface=None, pinned_genre=None,
                     maximum_duration=None):
        """Read eligible recording ranks before loading any musical or display profiles."""
        fresh = purpose == 'fresh'
        playable = playable_source_sql('s')
        params = dict(surface=surface, purpose=purpose)
        if maximum_duration is not None:
            params['maximum_duration'] = maximum_duration
            playable += ' AND (s.effective_duration_s IS NULL OR s.effective_duration_s<=:maximum_duration)'
        owned_sources = '' if fresh else f'''
            UNION ALL
            SELECT q.id,COALESCE(MIN(s.id) FILTER (WHERE s.library_origin IS NOT NULL),MIN(s.id))
            FROM subjects q CROSS JOIN track_sources s ON s.recording_id=q.id
            WHERE q.owned AND {playable} GROUP BY q.id
        '''
        eligibility = (f"r.is_discovery AND NOT {_OWNED} AND k.mode_key='all'" if fresh
                       else f'({_OWNED} OR r.is_discovery)')
        catalog_ranks = ''
        if pinned_genre:
            params['pinned_genre'] = pinned_genre
            catalog_ranks = f'''
                UNION ALL
                SELECT '', 'catalog', NULL, r.id, MIN(s.id), NULL
                FROM recordings r
                LEFT JOIN genre_catalog gd ON gd.key=r.effective_genre_key
                CROSS JOIN track_sources s ON s.recording_id=r.id
                WHERE COALESCE(gd.redirect_key,r.effective_genre_key)=:pinned_genre AND {playable}
                GROUP BY r.id
            '''
            eligibility = f"({eligibility} OR k.purpose='catalog')"
        fit_cte, fit_join, fit_score, fit_confidence, chill = '', '', 'NULL', 'NULL', 'NULL'
        if intensity is not None:
            sources = intensity
            params.update(**{f'source{i}': source for i, source in enumerate(sources)})
            source_params = ','.join(f':source{i}' for i in range(len(sources)))
            channels = ','.join(f"'{channel}'" for channel in INTENSITY_CHANNELS)
            fit_cte = f''', intensity_axes AS (
                SELECT q.id,MAX(v.score) FILTER (WHERE v.vibe IN ({channels})) AS score,
                       MAX(v.score) FILTER (WHERE v.vibe='{INTENSITY_ENERGIZE}') AS energize,
                       MAX(v.score) FILTER (WHERE v.vibe='{INTENSITY_RELEASE}') AS release,
                       MAX({vibe_confidence.confidence_sql('v')}) FILTER (WHERE v.vibe='{INTENSITY_ENERGIZE}') AS energize_confidence,
                       MAX({vibe_confidence.confidence_sql('v')}) FILTER (WHERE v.vibe='{INTENSITY_RELEASE}') AS release_confidence,
                       MAX({vibe_confidence.directional_sql('v')}) FILTER (WHERE v.vibe='relax') AS relax_high,
                       MIN({vibe_confidence.directional_sql('v', low=True)}) FILTER (WHERE v.vibe IN ({channels})) AS intensity_low,
                       COUNT(*) FILTER (WHERE v.vibe IN ({channels})) AS axes,
                       COUNT({vibe_confidence.confidence_sql('v')}) FILTER (WHERE v.vibe IN ({channels})) AS known_axes
                FROM subjects q
                CROSS JOIN recording_vibes v ON v.recording_id=q.id AND v.vibe IN ({channels},'relax')
                WHERE v.support>0 AND v.source IN ({source_params})
                GROUP BY q.id
            ), intensity AS (
                SELECT id,score,CASE WHEN energize>=COALESCE(release,-1)
                                    THEN energize_confidence ELSE release_confidence END AS confidence,
                       CASE WHEN relax_high IS NULL AND (axes=0 OR axes<>known_axes) THEN NULL
                            ELSE max(COALESCE(relax_high,0),CASE WHEN axes=known_axes
                                 THEN COALESCE(intensity_low,0) ELSE 0 END) END AS chill
                FROM intensity_axes
            )'''
            fit_join, fit_score, fit_confidence = 'LEFT JOIN intensity i ON i.id=q.id', 'i.score', 'i.confidence'
            chill = 'i.chill'
        pool_scope = 'p.surface=:surface AND p.pool_key=:purpose'
        member_cte, member_join, member_filter, mode = '', '', '', 'p.mode_key'
        if purpose == 'membership':
            member_cte = f'members AS MATERIALIZED ({_CURRENT_GROUP_MEMBERS}),'
            member_join = "LEFT JOIN members m ON p.purpose='membership' AND m.recording_id=c.recording_id"
            mode = 'COALESCE(m.mode_key,p.mode_key)'
            pool_scope += " AND p.mode_key='all'"
            member_filter = "AND (p.purpose<>'membership' OR m.mode_key IS NOT NULL)"
        if fresh_surface is not None:
            params['fresh_surface'] = fresh_surface
            pool_scope = f"({pool_scope} OR (p.surface=:fresh_surface AND p.pool_key='fresh' AND p.mode_key='all'))"
        needs_heard = fresh or fresh_surface is not None
        heard_cte = ', ' + _LISTENING_CANDIDATES if needs_heard else ''
        heard_join = 'LEFT JOIN heard h ON h.id=q.id' if needs_heard else ''
        heard = 'h.id IS NOT NULL' if needs_heard else 'NULL'
        last_started = 'h.last_started' if needs_heard else 'NULL'
        offered_cte = ', ' + _OFFERED_CANDIDATES if fresh_surface is not None else ''
        offered_join = 'LEFT JOIN offered o ON o.id=q.id' if offered_cte else ''
        last_offered = 'o.last_offered' if offered_cte else 'NULL'
        fresh_only = f"AND (k.purpose<>'fresh' OR (NOT q.owned AND NOT ({heard})))" if needs_heard else ''
        rows = self.conn.execute(f'''
            WITH {member_cte} pools AS MATERIALIZED (
                SELECT p.mode_key,p.pool_key AS purpose,p.id AS pool_id
                FROM recommendation_pools p WHERE {pool_scope}
            ), ranks AS MATERIALIZED (
                SELECT {mode} AS mode_key,p.purpose,p.pool_id,c.recording_id,c.rank,c.score
                FROM pools p
                JOIN resolved_recommendation_candidates c ON c.pool_id=p.pool_id
                {member_join}
                WHERE c.pool_id IN (SELECT pool_id FROM pools) {member_filter}
                {catalog_ranks}
            ), subjects AS MATERIALIZED (
                SELECT DISTINCT r.id,r.identity_key,{_OWNED} AS owned
                FROM ranks k CROSS JOIN recordings r ON r.id=k.recording_id
                WHERE r.redirect_recording_id IS NULL AND {eligibility}
            ), sources AS MATERIALIZED (
                SELECT q.id,COALESCE(MIN(s.id) FILTER (WHERE s.id=r.discovery_entry_id),MIN(s.id)) AS entry_id
                FROM subjects q CROSS JOIN recordings r ON r.id=q.id
                CROSS JOIN track_sources s ON s.recording_id=q.id
                WHERE NOT q.owned AND r.discovery_entry_id IS NOT NULL AND {playable}
                GROUP BY q.id
                {owned_sources}
            )
            {fit_cte} {heard_cte} {offered_cte}
            SELECT k.mode_key,k.purpose,k.pool_id,k.rank,k.score,q.id AS recording_id,
                   q.identity_key AS key,s.video_id,s.local_id,r.effective_title AS title,r.effective_artist AS artist,
                   s.effective_album AS album,s.effective_thumbnail AS thumbnail,s.effective_mb_year AS year,
                   s.effective_duration_s AS duration,COALESCE(g.name,r.effective_unresolved_genre) AS genre,
                   {fit_score} AS intensity_evidence,
                   {fit_confidence} AS intensity_confidence,
                   {chill} AS chill_evidence,
                   COALESCE({fit_score},0.5) AS intensity,
                   NOT q.owned AS _radio_fresh,{heard} AS heard,{last_started} AS last_started,
                   {last_offered} AS last_offered
            FROM ranks k CROSS JOIN subjects q ON q.id=k.recording_id
            LEFT JOIN sources u ON u.id=q.id AND k.purpose<>'catalog'
            CROSS JOIN track_sources s ON s.id=CASE WHEN k.purpose='catalog' THEN k.rank ELSE u.entry_id END
            JOIN recordings r ON r.id=q.id
            LEFT JOIN genre_catalog gd ON gd.key=r.effective_genre_key
            LEFT JOIN genre_catalog g ON g.key=COALESCE(gd.redirect_key,r.effective_genre_key)
            {fit_join} {heard_join} {offered_join}
            WHERE {playable} {fresh_only}
            ORDER BY k.mode_key,k.rank
        ''', params)
        return [dict(row) for row in rows]

    @lookup_read
    def playlist_queue(self, playlist_id):
        """The source queue in saved order, including an empty playlist."""
        rows = list(self.conn.execute(
            'SELECT ' + _METADATA + ' FROM playlist_items q JOIN track_sources e ON e.id=q.track_source_id '
            'JOIN catalog_tracks t ON t.id=e.id ' + _AUDIO_JOIN + 'WHERE q.playlist_id=? '
            'ORDER BY q.position', (playlist_id,)))
        if not rows and self.conn.execute('SELECT 1 FROM active_playlists WHERE id=?', (playlist_id,)).fetchone() is None:
            return None
        seen = set()
        queue = []
        for row in rows:
            recording = row['recording_id']
            if recording not in seen and row['available'] != 0:
                seen.add(recording)
                queue.append(dict(row))
        return queue

    @lookup_read
    def launch_seed(self, video):
        seed = self.conn.execute('SELECT ' + _METADATA + ' FROM catalog_tracks t ' + _AUDIO_JOIN + 'WHERE t.video_id=?',
                                 (video,)).fetchone()
        if seed is None:
            return None
        return self._store.tracks.preferred_playback_sources([video]).get(video) or dict(seed)

    @lookup_read
    def starter_group_tracks(self, count, maximum):
        """Read the published group heads and their current playable YouTube sources."""
        return [dict(row) for row in self.conn.execute(f'''
            WITH members AS ({_CURRENT_GROUP_MEMBERS}), selected AS (
                SELECT s.id AS pool_id FROM recommendation_pools s
                WHERE s.surface='radio' AND s.mode_key='all' AND s.pool_key='membership'
            ), positions AS (
                SELECT m.mode_key,c.recording_id,c.rank,c.score,s.pool_id,
                       ROW_NUMBER() OVER (PARTITION BY m.mode_key ORDER BY c.rank) AS position
                FROM selected s CROSS JOIN members m
                JOIN resolved_recommendation_candidates c ON c.pool_id=s.pool_id AND c.recording_id=m.recording_id
                WHERE c.pool_id=(SELECT pool_id FROM selected)
            ), ranked AS MATERIALIZED (
                SELECT * FROM positions
                -- Empty groups cannot consume the starter-card budget.
                WHERE position<=MAX(2,:count/MAX(1,(SELECT COUNT(DISTINCT mode_key) FROM positions))+1)
            ), subjects AS (
                SELECT DISTINCT t.recording_id FROM ranked r
                CROSS JOIN ({recording_library.ENRICHMENT_SQL}) t ON t.recording_id=r.recording_id
            ),
            sources AS MATERIALIZED ({_STARTER_SOURCES})
            SELECT {_METADATA},r.mode_key AS _radio_mode,r.score,r.rank AS pool_rank,
                   r.pool_id
            FROM ranked r JOIN sources u ON u.recording_id=r.recording_id
            CROSS JOIN catalog_tracks t ON t.id=u.entry_id
            {_AUDIO_JOIN}
            ORDER BY r.position,r.mode_key
        ''', {'count': count, 'maximum': maximum})]

    @lookup_read
    def starter_library_tracks(self, maximum):
        """Return eligible Library YouTube source representatives before any pool is published."""
        return [dict(row) for row in self.conn.execute(f'''
            WITH subjects AS ({recording_library.RECORDINGS_SQL}), sources AS MATERIALIZED ({_STARTER_SOURCES})
            SELECT {_METADATA} FROM sources u CROSS JOIN catalog_tracks t ON t.id=u.entry_id
            {_AUDIO_JOIN} ORDER BY u.entry_id
        ''', {'maximum': maximum})]

    @lookup_read
    def recording_group(self, recording_id):
        """Snapshot the current group for one queue occurrence."""
        row = self.conn.execute('''
            SELECT g.external_key FROM group_members m JOIN taste_groups g ON g.id=m.group_id
            WHERE m.recording_id=? AND g.name IS NOT NULL
        ''', (recording_id,)).fetchone()
        return row[0] if row else None

    @lookup_read
    def launch_pools(self, key):
        """Resolve the selected leaf and the shared familiar reserve."""
        # The launch seed follows its current Library membership. A recording
        # outside the Library can still use the Home reserve.
        rows = self.conn.execute(f'''
                WITH leaf AS (
                    SELECT g.external_key FROM ({LIBRARY_RECORDINGS_SQL}) l
                    JOIN group_members gm ON gm.recording_id=l.recording_id
                    JOIN taste_groups g ON g.id=gm.group_id
                    WHERE l.identity_key=? AND g.name IS NOT NULL
                ), lanes(surface,purpose,group_key) AS (
                    SELECT 'radio','membership',external_key FROM leaf
                    UNION ALL SELECT 'home','wheelhouse',NULL
                )
                SELECT p.surface,l.group_key AS mode_key,p.id,
                       CASE WHEN l.group_key IS NULL THEN p.eligible_count ELSE (
                           SELECT count(*) FROM recommendation_candidates c
                           JOIN group_members gm ON gm.recording_id=c.recording_id
                           JOIN ({LIBRARY_RECORDINGS_SQL}) library ON library.recording_id=gm.recording_id
                           JOIN taste_groups g ON g.id=gm.group_id
                           WHERE c.pool_id=p.id AND g.external_key=l.group_key
                       ) END AS eligible_count
                FROM lanes l JOIN recommendation_pools p ON p.surface=l.surface
                  AND p.mode_key='all' AND p.pool_key=l.purpose''', (key,))
        return {row['surface']: dict(row) for row in rows if row['eligible_count']}

    @lookup_read
    def starting_group_tracks(self, pool, after, limit, wrap, *, group_key=None):
        """Read one circular window of prepared ranks and resolve playable YouTube sources."""
        representatives = playable_tracks_sql(
            'SELECT c.* FROM ranked r JOIN catalog_tracks c ON c.recording_id=r.recording_id',
            prefer_playback=True)
        if group_key is not None:
            # Rotate by position within this group; global pool ranks are
            # sparse after intersecting with current membership.
            ranks = f'''SELECT recording_id,rank,score,position<:after AS wrapped FROM (
                SELECT c.recording_id,c.rank,c.score,
                       row_number() OVER (ORDER BY c.rank)-1 AS position
                FROM taste_groups g
                JOIN group_members m ON m.group_id=g.id
                JOIN ({LIBRARY_RECORDINGS_SQL}) l ON l.recording_id=m.recording_id
                JOIN resolved_recommendation_candidates c ON c.recording_id=m.recording_id AND c.pool_id=:pool
                WHERE g.external_key=:group_key AND g.name IS NOT NULL
            ) ORDER BY wrapped,position LIMIT :limit'''
        else:
            ranks = '''SELECT *,0 AS wrapped FROM (SELECT recording_id,rank,score FROM resolved_recommendation_candidates
                WHERE pool_id=:pool AND rank>=:after ORDER BY rank LIMIT :limit)
                UNION ALL SELECT *,1 AS wrapped FROM (SELECT recording_id,rank,score FROM resolved_recommendation_candidates
                WHERE pool_id=:pool AND rank<:after ORDER BY rank LIMIT :wrap)'''
        return [dict(row) for row in self.conn.execute(
            f'WITH ranked AS MATERIALIZED ({ranks}), '
            f'representatives AS MATERIALIZED ({representatives}) '
            'SELECT ' + _METADATA + ',r.rank AS pool_rank,r.score FROM ranked r '
            'JOIN representatives t ON t.recording_id=r.recording_id ' + _AUDIO_JOIN + 'ORDER BY r.wrapped,r.rank',
            {'pool': pool, 'after': after, 'limit': limit, 'wrap': wrap,
             'group_key': group_key})]

    @lookup_read
    def rotation_facts(self, keys):
        """Current ownership and any listening, including generated Radio starts.

        Limit listening and offer history to the requested recordings. The
        taste-learning day counts exclude some listening that rotation uses.
        """
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        marks = in_placeholders(keys)
        rows = self.conn.execute(f'''
            WITH subjects AS MATERIALIZED (
                SELECT id,identity_key FROM recordings WHERE identity_key IN ({marks})
            ), {_LISTENING_CANDIDATES}, {_OFFERED_CANDIDATES},
            library AS ({LIBRARY_RECORDINGS_SQL})
            SELECT q.identity_key AS key,l.recording_id IS NOT NULL AS owned,h.id IS NOT NULL AS heard,
                   h.last_started,o.last_offered
            FROM subjects q
            LEFT JOIN library l ON l.recording_id=q.id
            LEFT JOIN heard h ON h.id=q.id
            LEFT JOIN offered o ON o.id=q.id
        ''', keys).fetchall()
        return {row['key']: dict(row) for row in rows}

    @lookup_read
    def seed_listening_counts(self, keys, now, *, days):
        """Recent real listens across sources, including generated playback.

        A dated observation supplies one listening day, never an invented play
        count. Exact plays cover that account's observation for the same day.
        Choice receipts and merely showing or launching a song are not listens.
        """
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        subjects = '''subjects AS MATERIALIZED (
            SELECT id,identity_key FROM recordings
            WHERE identity_key IN (SELECT value FROM json_each(:keys))
        )'''
        params = {'keys': json.dumps(keys), 'now': now, 'since': now - days * 86400,
                  'first_day': (date.fromisoformat(day_at(now - days * 86400, 'UTC'))
                                - timedelta(days=1)).isoformat(),
                  'last_day': (date.fromisoformat(day_at(now, 'UTC')) + timedelta(days=1)).isoformat()}
        counts = dict(self.conn.execute(f'''
            WITH {subjects}, exact AS (
                SELECT q.identity_key,e.id FROM subjects q CROSS JOIN play_events e
                ON e.recording_id=q.id WHERE e.played_at BETWEEN :since AND :now
                UNION ALL
                SELECT q.identity_key,e.id FROM subjects q CROSS JOIN play_events e
                ON e.recording_id IS NULL AND e.unresolved_subject_key=q.identity_key
                WHERE e.played_at BETWEEN :since AND :now
            ) SELECT identity_key,COUNT(*) FROM exact GROUP BY identity_key
        ''', params))
        observations = self.conn.execute(f'''
            WITH {subjects}, observed AS (
                SELECT q.id,q.identity_key,o.account_id,o.day,o.timezone FROM subjects q
                CROSS JOIN listening_observations o ON o.recording_id=q.id
                WHERE o.precision='calendar_day' AND o.day BETWEEN :first_day AND :last_day
                UNION ALL
                SELECT q.id,q.identity_key,o.account_id,o.day,o.timezone FROM subjects q
                CROSS JOIN listening_observations o
                ON o.recording_id IS NULL AND o.unresolved_subject_key=q.identity_key
                WHERE o.precision='calendar_day' AND o.day BETWEEN :first_day AND :last_day
            ) SELECT DISTINCT o.identity_key,o.account_id,o.day,o.timezone FROM observed o
            WHERE NOT EXISTS (
                SELECT 1 FROM play_event_subjects e JOIN play_event_calendar c ON c.event_id=e.id
                WHERE e.identity_key=o.identity_key AND e.account_id IS o.account_id
                  AND c.day=o.day AND e.played_at<=:now
            )
        ''', params)
        for row in observations:
            today = date.fromisoformat(day_at(now, row['timezone']))
            age = (today - date.fromisoformat(row['day'])).days
            if 0 <= age < days:
                counts[row['identity_key']] = counts.get(row['identity_key'], 0) + 1
        return counts

    @lookup_read
    def cluster_tracks(self, keys):
        if not keys:
            return []
        qs = in_placeholders(keys)
        return [dict(row) for row in self.conn.execute('WITH ' + RATING_CTE + ' SELECT ' + _RANKED + _CATALOG +
            f'WHERE t.identity_key IN ({qs})' + _PLAYABLE + 'ORDER BY t.id', keys)]

    @lookup_read
    def genre_labels(self):
        return [genre for genre, in self.conn.execute(
            'SELECT DISTINCT genre FROM catalog_tracks WHERE genre IS NOT NULL ORDER BY genre')]

    @lookup_read
    def genre_tracks(self, labels, after, limit):
        if not labels:
            return []
        qs = in_placeholders(labels)
        return [dict(row) for row in self.conn.execute('WITH ' + RATING_CTE + ' SELECT ' + _RANKED + _CATALOG +
            f'WHERE t.id>? AND t.genre IN ({qs})' + _PLAYABLE + 'ORDER BY t.id LIMIT ?',
            (after, *labels, limit))]

    @lookup_read
    def fallback_tracks(self, limit, *, after=0):
        return [dict(row) for row in self.conn.execute(
            'SELECT ' + _METADATA + f' FROM ({PLAYABLE_LIBRARY_SQL}) t ' + _AUDIO_JOIN +
            'WHERE t.id>? ORDER BY t.id LIMIT ?', (after, limit))]

    @lookup_read
    def details(self, videos):
        videos = list(dict.fromkeys(videos))
        if not videos:
            return {}
        qs = in_placeholders(videos)
        return {row['video_id']: dict(row) for row in self.conn.execute(
            'SELECT ' + _METADATA + ' FROM catalog_tracks t ' + _AUDIO_JOIN +
            f'WHERE t.video_id IN ({qs})', videos)}

    @lookup_read
    def recording_details(self, keys):
        """Current metadata for selected recordings, including playable files.

        A recording has one place in a stream regardless of its source count.
        Source preference and availability choose the representative audio row;
        storage type never affects the recording's recommendation rank.
        Novelty belongs to rotation_facts, which also accounts for listening;
        refreshing metadata must not replace that classification with ownership.
        """
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        # Scope the canonical listening-day projection before its aggregation.
        # Joining the global counts view would recount every song's history
        # each time a stream requests metadata for a few recordings.
        listening, names = listening_views.materialized(
            keys, needed=('eligible_listening_evidence', 'listening_day_counts'))
        selected = ('SELECT t.* FROM requested_listening_subjects q '
                    'CROSS JOIN catalog_tracks t ON t.recording_id=q.recording_id')
        rows = [dict(row) for row in self.conn.execute(
            'WITH ' + listening +
            ', requested_recordings AS (SELECT DISTINCT recording_id FROM requested_listening_subjects '
            'WHERE recording_id IS NOT NULL),' +
            rating_cte(selected=True) + ' SELECT ' + _DETAILS +
            f' FROM ({playable_tracks_sql(selected, prefer_playback=True)}) t ' +
            _AUDIO_JOIN + RATING_JOIN + f'LEFT JOIN {names["listening_day_counts"]} p ON p.identity_key=t.identity_key', keys)]
        missing_browse = [row['id'] for row in rows if not row['album_browse_id'] and row['album']]
        browse = track_album_browse_ids(self.conn, self.album_tracks_table, missing_browse) if missing_browse else {}
        for row in rows:
            row['album_browse'] = row['album_browse_id'] or browse.get(row['id'])
        return {row['key']: row for row in rows}
