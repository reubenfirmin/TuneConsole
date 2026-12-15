"""Ranked, playable library candidate reads.

These queries preserve SQL ordering and bounded limits. Surface composition,
personalized scoring and lane selection remain in rec.surfaces above persistence.
"""
from yt_playlist.repos import recording_library
from yt_playlist.repos.catalog_query import LIBRARY_TRACKS_SQL, playable_tracks_sql
from yt_playlist.repos.rating_queries import liked_music_selection, LIKED, RATING_JOIN
from yt_playlist.repos.base import Repo, snapshot_read
from yt_playlist.repos.rec_eligibility import exclude_ids, duration_clause
from yt_playlist.core.sql import in_placeholders


class RecCandidatesRepo(Repo):
    @snapshot_read
    def revisit_candidates(self, criteria, *, maximum_duration, keys=None, limit=90):
        """Quiet liked/repeated songs, including actual generated-source listening.

        Exact events count as plays; calendar-only imports contribute once on days
        without an exact event. Membership in a generated playlist has no effect.
        Twenty recorded plays gives a song the longer, six-month rest.
        """
        return self._quiet_favorites(criteria, maximum_duration=maximum_duration, keys=keys,
                                     order='COALESCE(h.plays,0),h.last_played,n.key', limit=limit,
                                     scoped_listening=True)

    def _quiet_favorites(self, criteria, *, maximum_duration, keys, order, limit, scoped_listening=False):
        restriction = ''
        if keys is not None:
            keys = tuple(dict.fromkeys(keys))
            if not keys:
                return []
            restriction = ' AND t.identity_key IN (' + in_placeholders(keys) + ')'
        sources = ''
        leading_keys, trailing_keys = (), keys or ()
        if criteria:
            scope = recording_library.library_playback_sources_sql()
            eligible = (f'SELECT t.id,t.recording_id,t.identity_key,t.video_id,t.local_id,t.library_origin,'
                        f't.title,t.artist,t.album,t.thumbnail FROM ({scope}) t '
                        f'WHERE {duration_clause("t.duration_s", maximum_duration)}{restriction}')
            representatives = f'''FROM (
                SELECT e.*,ROW_NUMBER() OVER (
                    PARTITION BY e.recording_id ORDER BY e.video_id IS NULL,e.library_origin IS NULL,e.id
                ) AS choice FROM ({eligible}) e
            ) t {RATING_JOIN} WHERE t.choice=1'''
        else:
            # Comfort already has the song metadata. Choose the same playable
            # Library YouTube source from a single read of the eligible sources.
            sources = f'''eligible_sources AS MATERIALIZED (
                SELECT s.id,t.recording_id,t.identity_key,s.video_id,s.library_origin
                FROM ({recording_library.RECORDINGS_SQL}) t CROSS JOIN track_sources s USING(recording_id)
                WHERE ((NULLIF(trim(s.video_id),'') IS NOT NULL AND COALESCE(s.effective_available,1)<>0)
                      OR ({recording_library.local_playable_sql('s')}))
                  AND {duration_clause('s.effective_duration_s', maximum_duration)}{restriction}
            ), preferred_sources AS MATERIALIZED (
                SELECT COALESCE(MIN(id) FILTER (WHERE video_id IS NOT NULL AND library_origin IS NOT NULL),
                    MIN(id) FILTER (WHERE video_id IS NOT NULL),MIN(id)) AS id
                FROM eligible_sources GROUP BY recording_id
            ), '''
            representatives = f'FROM eligible_sources t JOIN preferred_sources chosen USING(id) {RATING_JOIN}'
            leading_keys, trailing_keys = keys or (), ()
        descriptions = ('MIN(t.title) title,MIN(t.artist) artist,MIN(t.album) album,'
                        'MIN(t.video_id) video_id,MIN(t.local_id) local_id,MIN(t.thumbnail) thumbnail,') if criteria else ''
        display = 'n.recording_id,n.title,n.artist,n.album,n.video_id,n.local_id,n.thumbnail,' if criteria else ''
        filters = ('WHERE (n.liked=1 OR h.plays>=?) AND (h.last_played IS NULL OR '
                   'h.last_played<=CASE WHEN h.plays>=? THEN ? ELSE ? END) '
                   f'ORDER BY {order} LIMIT ?') if criteria else ''
        cutoffs = (criteria.repeated_plays, criteria.long_rest_plays, criteria.half_year,
                   criteria.month, limit) if criteria else ()
        if scoped_listening and not getattr(self.conn, '_is_reader', False):
            scoped_listening = self.conn.execute(
                "SELECT 1 FROM sqlite_temp_schema WHERE type='view' "
                "AND name IN ('play_event_subjects','listening_days','play_event_calendar') LIMIT 1"
            ).fetchone() is None
        if scoped_listening:
            # Probe only the prepared recordings and their unresolved aliases.
            exact_plays = ('SELECT n.key,p.id,p.account_id,p.played_at,p.day FROM names n '
                'CROSS JOIN play_events p ON p.recording_id=n.recording_id '
                'UNION ALL SELECT n.key,p.id,p.account_id,p.played_at,p.day FROM names n '
                'CROSS JOIN play_events p ON p.recording_id IS NULL AND p.unresolved_subject_key=n.key')
            exact_days = ('SELECT DISTINCT CAST(pe.key AS TEXT) identity_key,pe.account_id,pe.day '
                'FROM exact_plays pe WHERE pe.day IS NOT NULL')
            # Exact plays already count, including generated plays. Any date
            # left over can only come from a calendar observation.
            calendar_days = ('SELECT n.key identity_key,o.account_id,o.day FROM names n '
                'CROSS JOIN listening_observations o ON o.recording_id=n.recording_id WHERE o.day IS NOT NULL '
                'UNION SELECT n.key,o.account_id,o.day FROM names n CROSS JOIN listening_observations o '
                'ON o.recording_id IS NULL AND o.unresolved_subject_key=n.key WHERE o.day IS NOT NULL')
        else:
            exact_plays = ('SELECT pe.identity_key key,pe.id,pe.account_id,pe.played_at '
                           'FROM play_event_subjects pe WHERE pe.identity_key IN (SELECT key FROM names)')
            exact_days = ('SELECT CAST(pe.key AS TEXT) identity_key,pe.account_id,c.day '
                          'FROM exact_plays pe JOIN play_event_calendar c ON c.event_id=pe.id')
            calendar_days = 'SELECT identity_key,account_id,day FROM listening_days WHERE identity_key IN (SELECT key FROM names)'
        # Give the reconciled listening key text affinity for indexed joins.
        with liked_music_selection(self._store) as (ratings, rating_params):
            rows = self.conn.execute(
                f'WITH {ratings},{sources}names AS MATERIALIZED (SELECT t.identity_key key,MIN(t.recording_id) recording_id,'
                f'{descriptions}'
                f'MAX(CASE WHEN {LIKED} THEN 1 ELSE 0 END) liked '
                f'{representatives} '
                'GROUP BY t.identity_key), '
                f'exact_plays AS MATERIALIZED ({exact_plays}), '
                f'exact_days AS MATERIALIZED ({exact_days}), '
                f'calendar_days AS ({calendar_days}), heard AS ('
                'SELECT pe.key identity_key,pe.played_at at FROM exact_plays pe '
                "UNION ALL SELECT d.identity_key,CAST(strftime('%s',d.day||' 12:00:00') AS REAL)+86400 "
                'FROM calendar_days d LEFT JOIN exact_days pe ON pe.identity_key=d.identity_key '
                'AND pe.account_id=d.account_id AND pe.day=d.day WHERE pe.identity_key IS NULL), '
                'totals AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key, '
                'COUNT(*) plays,MAX(at) last_played FROM heard GROUP BY identity_key) '
                f'SELECT n.key,{display}n.liked,COALESCE(h.plays,0) plays,'
                'h.last_played FROM names n '
                'LEFT JOIN totals h ON h.identity_key=n.key '
                f'{filters}', (*rating_params, *leading_keys, *trailing_keys, *cutoffs)).fetchall()
        return [dict(row) for row in rows]

    @snapshot_read
    def comfort_candidates(self, criteria, *, maximum_duration, keys=None, limit=50) -> list[dict]:
        """Liked or repeatedly heard favorites with no listening during their rest."""
        return self._quiet_favorites(criteria, maximum_duration=maximum_duration,
                                     keys=keys, order='COALESCE(h.plays,0) DESC,h.last_played,n.key',
                                     limit=limit, scoped_listening=True)

    @snapshot_read
    def comfort_facts(self, *, maximum_duration, keys):
        return self._quiet_favorites(None, maximum_duration=maximum_duration, keys=keys,
                                     order=None, limit=None, scoped_listening=True)

    @snapshot_read
    def more_like_rotation(self, *, seed_limit, limit, maximum_plays, maximum_duration,
                           excluded_playlists) -> list[dict]:
        """Barely played co-members of playlists containing the most-played seeds."""
        seed_excl = exclude_ids('pt.playlist_id', excluded_playlists)
        eligible = (f"SELECT c.*,s.local_id FROM ({LIBRARY_TRACKS_SQL}) c "
                    f"JOIN track_sources s ON s.id=c.id WHERE c.title<>'' AND {duration_clause('c.duration_s', maximum_duration)}")
        rows = self.conn.execute(
            "WITH tp AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key, "
            "COUNT(*) c FROM listening_days GROUP BY identity_key), "
            " seeds AS (SELECT identity_key k FROM tp ORDER BY c DESC LIMIT :seed_limit), "
            " seedpl AS (SELECT DISTINCT pt.playlist_id pid FROM playlist_tracks pt "
            "            JOIN catalog_tracks t ON t.id=pt.track_id JOIN seeds s ON s.k=t.identity_key"
            f"            WHERE 1=1{seed_excl}), "
            f" representatives AS MATERIALIZED ({playable_tracks_sql(eligible)}), "
            " cand AS (SELECT t.identity_key key, MIN(c.recording_id) recording_id, "
            "                 COUNT(DISTINCT pt.playlist_id) sp, COALESCE(MAX(tp.c),0) plays "
            "          FROM playlist_tracks pt JOIN seedpl ON seedpl.pid=pt.playlist_id "
            "          JOIN catalog_tracks t ON t.id=pt.track_id "
            "          JOIN representatives c ON c.recording_id=t.recording_id "
            "          LEFT JOIN tp ON tp.identity_key=t.identity_key "
            "          GROUP BY t.identity_key) "
            "SELECT cand.key,c.title,c.artist,c.album,c.video_id,c.local_id,c.recording_id,c.thumbnail,sp,plays "
            "FROM cand JOIN representatives c USING(recording_id) "
            'WHERE cand.key NOT IN (SELECT k FROM seeds) AND plays<=:maximum_plays '
            'ORDER BY sp DESC, plays ASC, key LIMIT :limit',
            {'seed_limit': seed_limit, 'limit': limit, 'maximum_plays': maximum_plays}).fetchall()
        return [{"key": r["key"], "title": r["title"], "artist": r["artist"], "album": r["album"] or "",
                 "video_id": r["video_id"], "local_id": r["local_id"], "recording_id": r["recording_id"],
                 "thumbnail": r["thumbnail"], "plays": r["plays"],
                 "shared_playlists": r["sp"]} for r in rows]

    @snapshot_read
    def deep_cuts(self, *, maximum_duration, minimum_artist_plays, limit=40) -> list[dict]:
        """Each heavily played artist's least-played track, ordered by affinity."""
        rows = self.conn.execute(
            "WITH tp AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key, "
            "COUNT(*) c FROM listening_days GROUP BY identity_key), "
            " hot_artists AS MATERIALIZED ("
            "   SELECT r.effective_artist AS artist FROM recordings r "
            "   JOIN tp ON tp.identity_key=r.identity_key "
            "   WHERE r.redirect_recording_id IS NULL "
            "     AND (r.has_saved_source OR r.has_eligible_listen OR r.in_collection_album) "
            "     AND r.effective_artist<>'' "
            "   GROUP BY r.effective_artist HAVING SUM(tp.c)>:minimum_artist_plays), "
            " lib_recs AS MATERIALIZED ("
            "   SELECT r.id AS recording_id,r.identity_key,r.effective_title AS title,"
            "          r.effective_artist AS artist,COALESCE(tp.c,0) plays "
            "   FROM recordings r LEFT JOIN tp ON tp.identity_key=r.identity_key "
            "   WHERE r.redirect_recording_id IS NULL "
            "     AND (r.has_saved_source OR r.has_eligible_listen OR r.in_collection_album) "
            "     AND r.effective_title<>'' AND r.effective_artist IN (SELECT artist FROM hot_artists)), "
            " chosen_src AS MATERIALIZED ("
            "   SELECT r.recording_id,"
            "          COALESCE(MIN(s.id) FILTER (WHERE s.library_origin IS NOT NULL),MIN(s.id)) AS src_id "
            "   FROM lib_recs r JOIN track_sources s ON s.recording_id=r.recording_id "
            f"   WHERE {duration_clause('s.effective_duration_s', maximum_duration)} "
            "     AND ((s.source_type='local' AND s.local_present=1 AND s.available=1) "
            "          OR (NULLIF(trim(s.video_id),'') IS NOT NULL AND s.effective_available IS NOT 0)) "
            "   GROUP BY r.recording_id), "
            " trk AS (SELECT r.identity_key key,r.recording_id,r.title,r.artist,"
            "                s.effective_album AS album,s.video_id,s.local_id,s.effective_thumbnail AS thumbnail,"
            "                r.plays "
            "         FROM chosen_src c JOIN lib_recs r ON r.recording_id=c.recording_id "
            "         JOIN track_sources s ON s.id=c.src_id), "
            " ap AS (SELECT artist, SUM(plays) total FROM trk GROUP BY artist), "
            " r AS (SELECT trk.*, ap.total atot, "
            "        ROW_NUMBER() OVER (PARTITION BY trk.artist ORDER BY trk.plays ASC, trk.key) rn "
            '       FROM trk JOIN ap ON ap.artist=trk.artist WHERE ap.total>:minimum_artist_plays) '
            "SELECT key,recording_id,title,artist,album,video_id,local_id,thumbnail,plays,atot FROM r WHERE rn=1 "
            'ORDER BY atot DESC, plays ASC, key LIMIT :limit',
            {'limit': limit, 'minimum_artist_plays': minimum_artist_plays}).fetchall()
        return [{"key": r["key"], "title": r["title"], "artist": r["artist"], "album": r["album"] or "",
                 "video_id": r["video_id"], "local_id": r["local_id"], "recording_id": r["recording_id"],
                 "thumbnail": r["thumbnail"], "plays": r["plays"],
                 "artist_plays": r["atot"]} for r in rows]

    @snapshot_read
    def complete_playlist(self, playlist_id, *, maximum_duration, artist_weight, limit=20) -> list[dict]:
        """Owned tracks fitting a playlist, ranked by artist and co-occurrence."""
        eligible = (f"SELECT c.*,s.local_id FROM ({LIBRARY_TRACKS_SQL}) c "
                    f"JOIN track_sources s ON s.id=c.id WHERE c.title<>'' AND {duration_clause('c.duration_s', maximum_duration)}")
        rows = self.conn.execute(
            "WITH pm AS (SELECT t.identity_key key, t.artist FROM playlist_tracks pt "
            "            JOIN catalog_tracks t ON t.id=pt.track_id WHERE pt.playlist_id=:pid), "
            " pa AS (SELECT DISTINCT artist FROM pm WHERE artist<>''), "
            " shared AS (SELECT DISTINCT pt.playlist_id pid FROM playlist_tracks pt "
            "            JOIN catalog_tracks t ON t.id=pt.track_id JOIN pm ON pm.key=t.identity_key "
            "            WHERE pt.playlist_id<>:pid), "
            f" representatives AS MATERIALIZED ({playable_tracks_sql(eligible)}), "
            " cand AS (SELECT t.identity_key key, MIN(c.recording_id) recording_id, "
            "                 MAX(CASE WHEN t.artist IN (SELECT artist FROM pa) THEN 1 ELSE 0 END) sa, "
            "                 COUNT(DISTINCT CASE WHEN pt.playlist_id IN (SELECT pid FROM shared) "
            "                                THEN pt.playlist_id END) cooc "
            "          FROM catalog_tracks t JOIN playlist_tracks pt ON pt.track_id=t.id "
            "          JOIN representatives c ON c.recording_id=t.recording_id "
            "          WHERE t.identity_key NOT IN (SELECT key FROM pm) "
            "          GROUP BY t.identity_key) "
            "SELECT cand.key,c.title,c.artist,c.album,c.video_id,c.local_id,c.recording_id,c.thumbnail,sa,cooc "
            "FROM cand JOIN representatives c USING(recording_id) "
            'WHERE sa=1 OR cooc>0 ORDER BY (sa*:artist_weight+cooc) DESC, cooc DESC, key LIMIT :limit',
            {'pid': playlist_id, 'limit': limit, 'artist_weight': artist_weight}).fetchall()
        return [{"key": r["key"], "title": r["title"], "artist": r["artist"], "album": r["album"] or "",
                 "video_id": r["video_id"], "local_id": r["local_id"], "recording_id": r["recording_id"],
                 "thumbnail": r["thumbnail"],
                 "same_artist": bool(r["sa"]), "cooc": r["cooc"]} for r in rows]
