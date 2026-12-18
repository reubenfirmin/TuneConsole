"""ChartsRepo: play-history statistics for the charts / artist / playlist UI pages
(most-played songs and artists, per-playlist listen stats, and per-track detail views).
"""
from contextlib import contextmanager
import datetime as dt
import math

from yt_playlist.repos.rating_queries import LIKED, RATING_CTE, RATING_JOIN, rating_cte
from yt_playlist.repos.base import Repo, snapshot_read
from yt_playlist.repos import listening_views
from yt_playlist.repos.album_navigation import track_album_browse_ids
from yt_playlist.repos import artist_catalog as artists
from yt_playlist.repos.catalog_query import playable_tracks_sql, playable_source_sql
from yt_playlist.repos.playlist_entry_rules import PLAYLIST_RECORDINGS_SQL
from yt_playlist.repos.recording_library import IN_LIBRARY_SQL, TRACKS_SQL as LIBRARY_TRACKS_SQL, library_tracks_sql
from yt_playlist.core.sql import chunked, in_placeholders

_UNIX_EPOCH = dt.date(1970, 1, 1)
_MIN_DAY_ORD = (dt.date.min - _UNIX_EPOCH).days
_MAX_DAY_ORD = (dt.date.max - _UNIX_EPOCH).days

# Keep the occurrence's upload for playlist actions. Its credits and album
# only describe the saved song while the upload still belongs to that song.
_PLAYLIST_DISPLAY_SQL = f'''{PLAYLIST_RECORDINGS_SQL}
    LEFT JOIN track_sources display ON display.id=CASE WHEN s.recording_id=saved.id THEN s.id
        ELSE (SELECT alt.id FROM track_sources alt WHERE alt.recording_id=saved.id
              ORDER BY alt.playback_preferred DESC,alt.id LIMIT 1) END
    LEFT JOIN genre_catalog d ON d.key=saved.effective_genre_key
    LEFT JOIN genre_catalog g ON g.key=COALESCE(d.redirect_key,d.key)
'''


def _day_bound(ts):
    """Return the smallest ISO calendar day whose UTC noon timestamp is >= ts."""
    ts = float(ts)
    offset = math.ceil((ts - 43200.0) / 86400.0)
    while offset * 86400.0 + 43200.0 < ts:
        offset += 1
    while (offset - 1) * 86400.0 + 43200.0 >= ts:
        offset -= 1
    if offset < _MIN_DAY_ORD:
        return '0000-01-01'
    if offset > _MAX_DAY_ORD:
        return '9999-12-32'
    return (_UNIX_EPOCH + dt.timedelta(days=offset)).isoformat()


def _day_window_sql(since=None, until=None):
    clauses, params = [], {}
    if since is not None:
        clauses.append('day>=:min_day')
        params['min_day'] = _day_bound(since)
    if until is not None:
        clauses.append('day<:max_day')
        params['max_day'] = _day_bound(until)
    return (' WHERE ' + ' AND '.join(clauses) if clauses else ''), params


def _windowed_listening_days_cte(since=None, until=None):
    where, params = _day_window_sql(since, until)
    if not where:
        return (
            'window_days AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key, COUNT(*) c '
            'FROM listening_days GROUP BY identity_key)',
            params,
        )
    return (
        f'scoped_days AS (SELECT DISTINCT account_id, CAST(identity_key AS TEXT) identity_key, day '
        f'FROM eligible_listening_evidence{where}), '
        'window_days AS MATERIALIZED (SELECT identity_key, COUNT(*) c FROM scoped_days GROUP BY identity_key)',
        params,
    )

_PLAYABLE_LIBRARY_SQL = playable_tracks_sql(LIBRARY_TRACKS_SQL)

# Distinct (song, playlist) membership: dedups dup track rows so a play counts once per playlist.
_PL_MEMBERSHIP = ("SELECT DISTINCT t.identity_key ik, pt.playlist_id pid "
                  "FROM catalog_tracks t JOIN playlist_tracks pt ON pt.track_id=t.id")


def _normalize_ids(ids):
    if ids is None:
        return None
    return list(dict.fromkeys(int(item) for item in ids))


def _album_entries_for_album_sql(album_id_expr, tracklist_id_expr):
    return (
        "SELECT s.entry_id FROM album_track_occurrences o "
        "JOIN album_occurrence_sources s ON s.occurrence_id=o.id "
        "  AND NOT EXISTS ("
        "      SELECT 1 FROM album_occurrence_sources s2 "
        "      WHERE s2.occurrence_id=o.id "
        "        AND (s2.entry_id<s.entry_id OR (s2.entry_id=s.entry_id AND s2.provider<s.provider))) "
        f"WHERE o.tracklist_id={tracklist_id_expr} "
        "UNION ALL "
        "SELECT i.entry_id FROM album_item_observations i "
        f"WHERE i.album_id={album_id_expr} AND i.entry_id IS NOT NULL "
        "  AND NOT EXISTS ("
        "      SELECT 1 FROM album_track_occurrences o "
        "      JOIN album_occurrence_sources s ON s.occurrence_id=o.id "
        f"      WHERE o.tracklist_id={tracklist_id_expr} AND s.entry_id=i.entry_id)"
    )


def _album_entries_all_sql():
    return (
        "eligible_albums AS MATERIALIZED ("
        "    SELECT a.id album_id, a.current_tracklist_id FROM albums a "
        "    WHERE EXISTS ("
        "        SELECT 1 FROM album_provider_ids p "
        "        WHERE p.album_id=a.id AND p.is_primary=1 AND p.provider IN ('youtube','local')"
        "    )"
        "), album_entries AS ("
        "    SELECT ea.album_id, s.entry_id FROM eligible_albums ea "
        "    JOIN album_track_occurrences o ON o.tracklist_id=ea.current_tracklist_id "
        "    JOIN album_occurrence_sources s ON s.occurrence_id=o.id "
        "      AND NOT EXISTS ("
        "          SELECT 1 FROM album_occurrence_sources s2 "
        "          WHERE s2.occurrence_id=o.id "
        "            AND (s2.entry_id<s.entry_id OR (s2.entry_id=s.entry_id AND s2.provider<s.provider))) "
        "    UNION ALL "
        "    SELECT ea.album_id, i.entry_id FROM eligible_albums ea "
        "    JOIN album_item_observations i ON i.album_id=ea.album_id "
        "    WHERE i.entry_id IS NOT NULL "
        "      AND NOT EXISTS ("
        "          SELECT 1 FROM album_track_occurrences o "
        "          JOIN album_occurrence_sources s ON s.occurrence_id=o.id "
        "          WHERE o.tracklist_id=ea.current_tracklist_id AND s.entry_id=i.entry_id)"
        ")"
    )
# The listening-day projection combines evidence sources. Evaluate it once,
# giving its computed identity key the affinity needed for indexed lookups.
_PLAY_COUNTS_CTE = ("play_counts AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key,"
                    "COUNT(*) plays FROM listening_days GROUP BY identity_key)")
_TRACK_PLAYS = "COALESCE((SELECT plays FROM play_counts hi WHERE hi.identity_key=t.identity_key),0)"

# A Plays column describes listening, including generated playlists and repeats
# within a day. Imported day-only evidence contributes one play only when that
# account/recording/day has no exact event. Taste's listening_days stays separate.
def _display_play_counts_cte(*, selected=False):
    selection = 'recording_id IN (SELECT recording_id FROM requested_recordings)'
    events_filter = f'WHERE {selection}' if selected else ''
    observations_filter = f'AND {selection}' if selected else ''
    return f"""
    exact_play_days AS MATERIALIZED (
        SELECT account_id,CAST(identity_key AS TEXT) identity_key,day,COUNT(*) plays
        FROM play_event_subjects {events_filter} GROUP BY account_id,identity_key,day
    ), observed_play_days AS (
        SELECT DISTINCT account_id,CAST(identity_key AS TEXT) identity_key,day
        FROM listening_observation_subjects WHERE day IS NOT NULL {observations_filter}
    ), displayed_plays AS (
        SELECT identity_key,plays FROM exact_play_days
        UNION ALL
        SELECT o.identity_key,1 FROM observed_play_days o LEFT JOIN exact_play_days e
          ON e.account_id=o.account_id AND e.identity_key=o.identity_key AND e.day=o.day
        WHERE e.plays IS NULL
    ), play_counts AS MATERIALIZED (
        SELECT identity_key,SUM(plays) plays FROM displayed_plays GROUP BY identity_key
    )
    """


def _page_track_ctes(requested):
    """Ratings and plays for just one page's recordings, shared by its track lists."""
    return (f'requested_recordings AS MATERIALIZED ({requested}), '
            f'{rating_cte(selected=True)}, {_display_play_counts_cte(selected=True)}')


def _playlist_playback_ctes(*, observations_filter='', playlist_filter='', obs_since=False, obs_until=False):
    play_where = []
    player_where = [
        "video_id IS NOT NULL",
        "COALESCE(muted,0)=0 AND COALESCE(tab_muted,0)=0 AND COALESCE(paused,0)=0 AND COALESCE(volume,1)>0",
        "((kind='tick' AND position>0) OR (kind='state' AND playback_state='playing'))",
    ]
    if obs_since:
        play_where.append('played_at>=:obs_since')
        player_where.append('at>=:obs_since')
    if obs_until:
        play_where.append('played_at<:obs_until')
        player_where.append('at<:obs_until')
    play_filter = f" WHERE {' AND '.join(play_where)}" if play_where else ''
    player_filter = ' WHERE ' + ' AND '.join(player_where)
    return f"""
        WITH observations AS (
            SELECT account_id,played_at at,playlist_ytm_id context,membership_ref_id FROM play_events{play_filter}
            UNION ALL
            SELECT account_id,at,playlist_ytm_id,NULL FROM player_events INDEXED BY ix_player_event_audible_playback{player_filter}
        ), normalized_contexts AS (
            SELECT account_id,at,membership_ref_id,CASE
                WHEN context LIKE 'RDAMPL%' THEN substr(context,7)
                WHEN context LIKE 'VL%' THEN substr(context,3)
                ELSE context END context FROM observations {observations_filter}
        ), normalized AS (
            SELECT o.account_id,o.at,COALESCE(saved.playlist_scope_id,o.context) context FROM normalized_contexts o
            LEFT JOIN playlists saved ON saved.id=o.membership_ref_id
        ), selected_playlists AS (
            SELECT account_id,provider_playlist_id,id,playlist_scope_id,created_at
            FROM active_playlists {playlist_filter}
        ), playlist_contexts AS MATERIALIZED (
            -- Index both accepted keys. UNION keeps an identical pair of keys
            -- from counting the same observation twice.
            SELECT account_id,CAST(provider_playlist_id AS TEXT) context,id,playlist_scope_id,created_at,0 app_context
            FROM selected_playlists
            UNION
            SELECT account_id,CAST(playlist_scope_id AS TEXT),id,playlist_scope_id,created_at,
                   -- An app playlist has one durable identity regardless of the
                   -- account playing it, or a mirror attached after that play.
                   playlist_scope_id LIKE '@playlist:%'
            FROM selected_playlists
            UNION
            -- Local listens have no provider account. Their canonical playlist
            -- reference still resolves after an account or mirror is attached.
            SELECT NULL,CAST(playlist_scope_id AS TEXT),id,playlist_scope_id,created_at,0
            FROM selected_playlists
            WHERE playlist_scope_id NOT LIKE '@playlist:%'
        )
    """


_PLAYLIST_PLAYBACK_MATCH = """
    (p.account_id IS o.account_id OR p.app_context) AND p.context=o.context
    AND (p.created_at IS NULL OR o.at>=p.created_at)
"""


def _playlist_session_ctes(*, playlist_filter='', observations_filter='', obs_since=False, obs_until=False):
    """Use the same attributed session boundaries for listing and chart counts."""
    return f"""
        {_playlist_playback_ctes(playlist_filter=playlist_filter, observations_filter=observations_filter,
                                 obs_since=obs_since, obs_until=obs_until)}, attributed AS (
            SELECT o.account_id,o.at,p.id pid FROM normalized o
            LEFT JOIN playlist_contexts p ON {_PLAYLIST_PLAYBACK_MATCH}
        ), ordered AS (
            SELECT *,LAG(pid) OVER sequence previous,
                LAG(at) OVER sequence previous_at FROM attributed
            WINDOW sequence AS (PARTITION BY account_id ORDER BY at,pid)
        ), marked AS (
            SELECT account_id,at,pid,
                CASE WHEN previous IS NOT pid OR at-previous_at>:gap_seconds
                    THEN 1 ELSE 0 END session_start FROM ordered
        )
    """


class ChartsRepo(Repo):
    def _dimension_membership_ctes(self, dimension):
        """Return (ctes_sql, cat_expr, group_col) over distinct Library (identity_key, group)."""
        if dimension == 'artist':
            ctes = (
                "membership AS ("
                "    SELECT DISTINCT r.identity_key ik, ta.artist_id grp "
                "    FROM recordings r INDEXED BY ix_recordings_library_scope "
                "    CROSS JOIN track_sources e ON e.recording_id=r.id "
                f"    CROSS JOIN {self.entry_artists_table} ta ON ta.entry_id=e.id "
                f"    WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL}"
                ")"
            )
            return ctes, "'@artist:'||m.grp", 'm.grp'
        if dimension == 'album':
            if self.album_tracks_table == 'album_tracks':
                ctes = (
                    f"{_album_entries_all_sql()}, "
                    "membership AS ("
                    "    SELECT DISTINCT r.identity_key ik, ae.album_id grp "
                    "    FROM recordings r INDEXED BY ix_recordings_library_scope "
                    "    CROSS JOIN track_sources e ON e.recording_id=r.id "
                    "    JOIN album_entries ae ON ae.entry_id=e.id "
                    f"    WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL}"
                    ")"
                )
            else:
                ctes = (
                    "membership AS ("
                    "    SELECT DISTINCT r.identity_key ik, at.album_id grp "
                    "    FROM recordings r INDEXED BY ix_recordings_library_scope "
                    "    CROSS JOIN track_sources e ON e.recording_id=r.id "
                    f"    JOIN {self.album_tracks_table} at ON at.entry_id=e.id "
                    f"    WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL} "
                    "      AND EXISTS (SELECT 1 FROM album_provider_ids p WHERE p.album_id=at.album_id "
                    "                  AND p.is_primary=1 AND p.provider IN ('youtube','local'))"
                    ")"
                )
            return ctes, "'@album:'||m.grp", 'm.grp'
        if dimension == 'year':
            ctes = (
                "ident AS ("
                "    SELECT r.identity_key ik, "
                "           CASE WHEN substr(MIN(e.effective_mb_year),1,4) GLOB '[0-9][0-9][0-9][0-9]' "
                "                THEN CAST(CAST(substr(MIN(e.effective_mb_year),1,4) AS INTEGER)/10*10 AS TEXT) "
                "           END grp "
                "    FROM recordings r INDEXED BY ix_recordings_library_scope "
                "    JOIN track_sources e ON e.recording_id=r.id "
                f"    WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL} "
                "      AND e.effective_mb_year IS NOT NULL AND e.effective_mb_year<>'' "
                "    GROUP BY r.id"
                "), membership AS (SELECT ik, grp FROM ident WHERE grp IS NOT NULL)"
            )
            return ctes, 'm.grp', 'm.grp'
        if dimension == 'genre':
            ctes = (
                "ident AS ("
                "    SELECT r.identity_key ik, "
                "           NULLIF(COALESCE(g.name, r.effective_unresolved_genre),'') grp "
                "    FROM recordings r INDEXED BY ix_recordings_library_scope "
                "    LEFT JOIN genre_catalog d ON d.key=r.effective_genre_key "
                "    LEFT JOIN genre_catalog g ON g.key=COALESCE(d.redirect_key, r.effective_genre_key) "
                f"    WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL} "
                "      AND (r.effective_genre_key IS NOT NULL OR NULLIF(r.effective_unresolved_genre,'') IS NOT NULL) "
                "      AND EXISTS (SELECT 1 FROM track_sources e WHERE e.recording_id=r.id)"
                "), membership AS (SELECT ik, grp FROM ident WHERE grp IS NOT NULL)"
            )
            return ctes, 'm.grp', 'm.grp'
        raise ValueError(f"Unsupported chart dimension: {dimension}")

    @snapshot_read
    def ticker_thumbnails(self, dimension, ids=None) -> dict:
        """Local artwork for chart categories, optionally scoped to selected category IDs."""
        requested = _normalize_ids(ids)
        if requested is not None and not requested:
            return {}
        out = {}
        if dimension == "artist":
            if requested is None:
                rows = self.conn.execute(
                    f"SELECT '@artist:'||ta.artist_id cat,MIN(NULLIF(e.effective_thumbnail,'')) thumbnail "
                    f"FROM {self.entry_artists_table} ta "
                    "JOIN track_sources e ON e.id=ta.entry_id "
                    "JOIN recordings r ON r.id=e.recording_id "
                    f"WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL} "
                    "GROUP BY ta.artist_id"
                ).fetchall()
                out.update({r["cat"]: r["thumbnail"] for r in rows if r["thumbnail"]})
            else:
                for page in chunked(requested):
                    marks = in_placeholders(page)
                    rows = self.conn.execute(
                        f"SELECT '@artist:'||ta.artist_id cat,MIN(NULLIF(e.effective_thumbnail,'')) thumbnail "
                        f"FROM {self.entry_artists_table} ta "
                        "JOIN track_sources e ON e.id=ta.entry_id "
                        "JOIN recordings r ON r.id=e.recording_id "
                        f"WHERE ta.artist_id IN ({marks}) AND r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL} "
                        "GROUP BY ta.artist_id", page
                    ).fetchall()
                    out.update({r["cat"]: r["thumbnail"] for r in rows if r["thumbnail"]})
            return out
        if dimension == "album":
            if requested is not None and self.album_tracks_table == 'album_tracks':
                entries_sql = _album_entries_for_album_sql('a.id', 'a.current_tracklist_id')
                for page in chunked(requested):
                    marks = in_placeholders(page)
                    rows = self.conn.execute(
                        "SELECT '@album:'||a.id cat, "
                        "COALESCE(NULLIF(a.thumbnail,''), ("
                        "    SELECT MIN(NULLIF(e.effective_thumbnail,'')) "
                        f"    FROM ({entries_sql}) m "
                        "    JOIN track_sources e ON e.id=m.entry_id "
                        "    JOIN recordings r ON r.id=e.recording_id "
                        f"    WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL}"
                        ")) thumbnail "
                        "FROM albums a "
                        f"WHERE a.id IN ({marks}) "
                        "  AND (NULLIF(a.thumbnail,'') IS NULL OR EXISTS ("
                        f"      SELECT 1 FROM ({entries_sql}) m "
                        "      JOIN track_sources e ON e.id=m.entry_id "
                        "      JOIN recordings r ON r.id=e.recording_id "
                        f"      WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL}"
                        "  ))", page
                    ).fetchall()
                    out.update({r["cat"]: r["thumbnail"] for r in rows if r["thumbnail"]})
                return out
            if self.album_tracks_table == 'album_tracks':
                ctes = (
                    "WITH album_entries AS ("
                    "    SELECT t.album_id, s.entry_id "
                    "    FROM albums a "
                    "    JOIN album_tracklists t ON t.id=a.current_tracklist_id "
                    "    JOIN album_track_occurrences o ON o.tracklist_id=t.id "
                    "    JOIN album_occurrence_sources s ON s.occurrence_id=o.id "
                    "      AND NOT EXISTS ("
                    "          SELECT 1 FROM album_occurrence_sources s2 "
                    "          WHERE s2.occurrence_id=o.id "
                    "            AND (s2.entry_id<s.entry_id OR (s2.entry_id=s.entry_id AND s2.provider<s.provider))) "
                    "    UNION ALL "
                    "    SELECT i.album_id, i.entry_id "
                    "    FROM album_item_observations i "
                    "    WHERE i.entry_id IS NOT NULL "
                    "      AND NOT EXISTS ("
                    "          SELECT 1 FROM albums a "
                    "          JOIN album_track_occurrences o ON o.tracklist_id=a.current_tracklist_id "
                    "          JOIN album_occurrence_sources s ON s.occurrence_id=o.id "
                    "          WHERE a.id=i.album_id AND s.entry_id=i.entry_id)"
                    ") "
                )
            else:
                ctes = ''
            join_table = 'album_entries' if self.album_tracks_table == 'album_tracks' else self.album_tracks_table
            pages = [()] if requested is None else chunked(requested)
            for page in pages:
                filter_sql = f"AND a.id IN ({in_placeholders(page)}) " if requested is not None else ''
                rows = self.conn.execute(
                    ctes +
                    "SELECT '@album:'||a.id cat,COALESCE(NULLIF(a.thumbnail,''),MIN(NULLIF(e.effective_thumbnail,''))) thumbnail "
                    f"FROM albums a JOIN {join_table} at ON at.album_id=a.id "
                    "JOIN track_sources e ON e.id=at.entry_id "
                    "JOIN recordings r ON r.id=e.recording_id "
                    f"WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL} {filter_sql}"
                    "GROUP BY a.id", page
                ).fetchall()
                out.update({r["cat"]: r["thumbnail"] for r in rows if r["thumbnail"]})
            return out
        if dimension == "playlist":
            pages = [()] if requested is None else chunked(requested)
            for page in pages:
                filter_sql = f" AND p.id IN ({in_placeholders(page)})" if requested is not None else ''
                rows = self.conn.execute(
                    "SELECT '@playlist:'||p.id cat, "
                    "COALESCE(NULLIF(p.thumbnail,''), ("
                    "    SELECT MIN(NULLIF(e.effective_thumbnail,'')) "
                    "    FROM playlist_items pt "
                    "    JOIN track_sources e ON e.id=pt.track_source_id "
                    "    WHERE pt.playlist_id=p.id"
                    ")) thumbnail "
                    f"FROM playlists p WHERE p.is_current=1{filter_sql}", page
                ).fetchall()
                out.update({r["cat"]: r["thumbnail"] for r in rows if r["thumbnail"]})
            return out
        raise ValueError(f"No ticker artwork for dimension: {dimension}")

    @snapshot_read
    def album_browse_ids(self, ids=None) -> dict:
        """Chart release keys to a browsable source, preferring YouTube when present."""
        requested = _normalize_ids(ids)
        if requested is not None and not requested:
            return {}
        if self.album_tracks_table == 'album_tracks':
            entries_sql = _album_entries_for_album_sql('a.id', 'a.current_tracklist_id')
            exists_sql = (
                f"EXISTS (SELECT 1 FROM ({entries_sql}) m "
                "JOIN track_sources e ON e.id=m.entry_id "
                "JOIN recordings r ON r.id=e.recording_id "
                f"WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL})"
            )
        else:
            exists_sql = (
                f"EXISTS (SELECT 1 FROM {self.album_tracks_table} at "
                "JOIN track_sources e ON e.id=at.entry_id "
                "JOIN recordings r ON r.id=e.recording_id "
                f"WHERE at.album_id=a.id AND r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL})"
            )
        out = {}
        pages = [()] if requested is None else chunked(requested)
        for page in pages:
            id_filter = f"a.id IN ({in_placeholders(page)}) AND " if requested is not None else ''
            rows = self.conn.execute(
                "SELECT '@album:'||a.id k,COALESCE(y.provider_id,l.provider_id) b FROM albums a "
                "LEFT JOIN album_provider_ids y ON y.album_id=a.id AND y.provider='youtube' AND y.is_primary=1 "
                "LEFT JOIN album_provider_ids l ON l.album_id=a.id AND l.provider='local' AND l.is_primary=1 "
                f"WHERE {id_filter}COALESCE(y.provider_id,l.provider_id) IS NOT NULL AND {exists_sql}", page
            ).fetchall()
            out.update({r['k']: r['b'] for r in rows})
        return out

    @snapshot_read
    def album_labels(self, ids=None):
        requested = _normalize_ids(ids)
        if requested is not None and not requested:
            return {}
        out = {}
        pages = [()] if requested is None else chunked(requested)
        for page in pages:
            id_filter = f"a.id IN ({in_placeholders(page)}) AND " if requested is not None else ''
            for r in self.conn.execute(
                f"SELECT a.id,a.title FROM albums a WHERE {id_filter}EXISTS ("
                "SELECT 1 FROM album_provider_ids p WHERE p.album_id=a.id "
                "AND p.is_primary=1 AND p.provider IN ('youtube','local'))", page
            ):
                out[f'@album:{r[0]}'] = r[1]
        return out

    @snapshot_read
    def artist_labels(self, ids=None):
        requested = _normalize_ids(ids)
        if requested is not None and not requested:
            return {}
        out = {}
        pages = [()] if requested is None else chunked(requested)
        for page in pages:
            id_filter = f" WHERE id IN ({in_placeholders(page)})" if requested is not None else ''
            for row in self.conn.execute(f'SELECT id,name FROM artists{id_filter}', page):
                out[f'@artist:{row[0]}'] = row[1]
        return out

    @snapshot_read
    def playlist_labels(self, ids=None):
        """Playlist titles are presentation labels; local IDs retain account scope."""
        requested = _normalize_ids(ids)
        if requested is not None and not requested:
            return {}
        out = {}
        pages = [()] if requested is None else chunked(requested)
        for page in pages:
            id_filter = f" AND id IN ({in_placeholders(page)})" if requested is not None else ''
            for r in self.conn.execute(f"SELECT id,title FROM playlists WHERE is_current=1{id_filter}", page):
                out[f'@playlist:{r[0]}'] = r[1]
        return out

    @snapshot_read
    def history_bounds(self) -> tuple:
        """(earliest, latest) snapshot taken_at across all sync history, or (None, None) if empty.
        Lets the ticker size its candle periods to how much history actually exists."""
        from .listening_queries import OBS_ELIGIBLE_SQL

        pe_base = (
            'SELECT p.day FROM play_events p INDEXED BY ix_play_event_day '
            'WHERE p.day IS NOT NULL AND coalesce(p.is_generated,0)=0 '
            'AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id) '
        )
        obs_base = (
            'SELECT o.day FROM listening_observation_subjects o '
            f'WHERE o.day IS NOT NULL AND ({OBS_ELIGIBLE_SQL}) '
        )
        days = [
            row[0]
            for sql in (
                pe_base + 'ORDER BY p.day ASC LIMIT 1',
                pe_base + 'ORDER BY p.day DESC LIMIT 1',
                obs_base + 'ORDER BY o.day ASC LIMIT 1',
                obs_base + 'ORDER BY o.day DESC LIMIT 1',
            )
            if (row := self.conn.execute(sql).fetchone()) is not None
        ]
        if not days:
            return (None, None)
        r = self.conn.execute(
            "SELECT CAST(strftime('%s', ?||' 12:00:00') AS REAL) lo,"
            "CAST(strftime('%s', ?||' 12:00:00') AS REAL) hi",
            (min(days), max(days)),
        ).fetchone()
        return (r['lo'], r['hi'])

    @snapshot_read
    def corpus_distribution(self, dimension) -> dict:
        """Library composition for a ticker dimension: {category: song_count}, counted per
        distinct identity_key (one song = one unit) so it's comparable with listen_distribution.

        dimension: 'genre' | 'year' | 'album' | 'playlist'. Untagged songs are excluded.
        Playlist counts a song once per playlist it belongs to (memberships sum > #songs).
        """
        if dimension == "playlist":
            rows = self.conn.execute(
                "SELECT '@playlist:'||p.id cat, COUNT(DISTINCT e.recording_id) c "
                "FROM playlists p "
                "JOIN playlist_items pi ON pi.playlist_id=p.id "
                "JOIN track_sources e ON e.id=pi.track_source_id "
                "WHERE p.is_current=1 "
                "GROUP BY pi.playlist_id").fetchall()
        else:
            ctes, cat_expr, group_col = self._dimension_membership_ctes(dimension)
            rows = self.conn.execute(
                f"WITH {ctes} "
                f"SELECT {cat_expr} cat, COUNT(*) c FROM membership m GROUP BY {group_col}").fetchall()
        return {r["cat"]: r["c"] for r in rows}

    @snapshot_read
    def listen_distribution(self, dimension, since=None, until=None) -> dict:
        """History items per category in a time window: {category: count}, one item
        appearance whose snapshot taken_at is in [since, until) (None bound = open that side).
        Playlist sessions use playlist_session_starts instead of song membership.
        """
        days_cte, args = _windowed_listening_days_cte(since, until)
        ctes, cat_expr, group_col = self._dimension_membership_ctes(dimension)
        rows = self.conn.execute(
            f"WITH {days_cte}, {ctes} "
            f"SELECT {cat_expr} cat, SUM(hi.c) c FROM window_days hi "
            "JOIN membership m ON m.ik=hi.identity_key "
            f"GROUP BY {group_col}", args).fetchall()
        return {r["cat"]: r["c"] for r in rows}

    @snapshot_read
    def ticker_distributions(self, dimension, periods) -> tuple[dict, dict]:
        """Compute corpus and all requested listen-window distributions in one scan."""
        if not periods:
            return self.corpus_distribution(dimension), {}
        ctes, cat_expr, group_col = self._dimension_membership_ctes(dimension)
        params = {}
        lo_days, hi_days, all_bounded_lo, all_bounded_hi = [], [], True, True
        filter_exprs = []
        for idx, (_label, (lo, hi)) in enumerate(periods):
            conds = []
            if lo is not None:
                lo_day = _day_bound(lo)
                lo_days.append(lo_day)
                params[f'lo_{idx}'] = lo_day
                conds.append(f'day>=:lo_{idx}')
            else:
                all_bounded_lo = False
            if hi is not None:
                hi_day = _day_bound(hi)
                hi_days.append(hi_day)
                params[f'hi_{idx}'] = hi_day
                conds.append(f'day<:hi_{idx}')
            else:
                all_bounded_hi = False
            filter_exprs.append(
                f"COUNT(*) FILTER (WHERE {' AND '.join(conds)}) c{idx}" if conds else f"COUNT(*) c{idx}"
            )
        overall_clauses = []
        if all_bounded_lo and lo_days:
            params['all_lo'] = min(lo_days)
            overall_clauses.append('day>=:all_lo')
        if all_bounded_hi and hi_days:
            params['all_hi'] = max(hi_days)
            overall_clauses.append('day<:all_hi')
        overall_where = (' WHERE ' + ' AND '.join(overall_clauses)) if overall_clauses else ''
        sum_cols = ', '.join(f'COALESCE(SUM(hi.c{idx}),0) w{idx}' for idx in range(len(periods)))
        rows = self.conn.execute(
            f"WITH {ctes}, "
            "scoped_days AS ("
            "    SELECT DISTINCT account_id, CAST(identity_key AS TEXT) identity_key, day "
            f"    FROM eligible_listening_evidence{overall_where}"
            "), window_days AS MATERIALIZED ("
            f"    SELECT identity_key, {', '.join(filter_exprs)} FROM scoped_days GROUP BY identity_key"
            ") "
            f"SELECT {cat_expr} cat, COUNT(*) corpus, {sum_cols} "
            "FROM membership m LEFT JOIN window_days hi ON hi.identity_key=m.ik "
            f"GROUP BY {group_col}",
            params,
        ).fetchall()
        corpus = {}
        windows = {label: {} for label, _ in periods}
        for row in rows:
            cat = row['cat']
            corpus[cat] = row['corpus']
            for idx, (label, _) in enumerate(periods):
                count = row[f'w{idx}']
                if count > 0:
                    windows[label][cat] = count
        return corpus, windows

    @snapshot_read
    def get_playlist_listen_stats(self) -> dict:
        """Descriptive activity of member songs, wherever they were played.

        Recording membership is deduplicated before joining evidence, so another
        confirmed YouTube source changes playback membership without multiplying taste weight.
        This is not evidence of playing a playlist; use get_playlist_playback_stats
        for the playlist's own Last played and listening-session count.
        """
        rows = self.conn.execute(
            f"WITH membership AS ({_PL_MEMBERSHIP}) "
            "SELECT m.pid,COUNT(*) cnt,MAX(a.at) last FROM membership m "
            "JOIN listening_activity a ON a.identity_key=m.ik GROUP BY m.pid").fetchall()
        return {r["pid"]: (r["last"], r["cnt"]) for r in rows}

    @snapshot_read
    def get_playlist_playback_stats(self, *, gap_seconds) -> dict:
        """Actual playlist listening: {pid: (last_observed_playback, sessions)}.

        Resolve account-scoped playlist references and split sessions when
        the playlist changes or the gap between observations is too long.
        """
        rows = self.conn.execute(f"""
            {_playlist_session_ctes()}
            SELECT pid,MAX(at) last,SUM(session_start) sessions
            FROM marked WHERE pid IS NOT NULL GROUP BY pid
        """, {'gap_seconds': gap_seconds}).fetchall()
        return {r['pid']: (r['last'], r['sessions']) for r in rows}

    @snapshot_read
    def playlist_session_starts(self, *, gap_seconds, since=None, until=None):
        """One account-scoped, audible playlist start per listening session."""

        params = {'gap_seconds': gap_seconds}
        outer = []
        if since is not None:
            params['obs_since'] = since - gap_seconds - 1
            params['since'] = since
            outer.append('at>=:since')
        if until is not None:
            params['obs_until'] = until
            params['until'] = until
            outer.append('at<:until')
        outer_sql = ' AND ' + ' AND '.join(outer) if outer else ''
        rows = self.conn.execute(f"""
            {_playlist_session_ctes(obs_since=since is not None, obs_until=until is not None)}
            SELECT pid,at FROM marked WHERE pid IS NOT NULL AND session_start=1{outer_sql}
            ORDER BY at,pid
        """, params).fetchall()
        return [(r['pid'], r['at']) for r in rows]

    @snapshot_read
    def recently_played_playlist_scopes(self, since, until, *, scope=None):
        """Playlist objects with their own attributed playback in this window."""
        facts = _playlist_playback_ctes(observations_filter='WHERE at BETWEEN :since AND :until',
            playlist_filter='WHERE playlist_scope_id=:scope' if scope is not None else '')
        rows = self.conn.execute(f"""
            {facts}
            SELECT DISTINCT p.playlist_scope_id FROM normalized o
            JOIN playlist_contexts p ON {_PLAYLIST_PLAYBACK_MATCH}
        """, {'since': since, 'until': until, 'scope': scope})
        return {row[0] for row in rows}

    @snapshot_read
    def get_playlist_track_recency(self, *, include_generated=False, playlist_id=None) -> dict:
        """Per-playlist {playlist_id: [per-track last-played ts | None, ...]}, one entry per distinct
        track, its newest snapshot (None = never played). Unlike get_playlist_listen_stats (which
        collapses to the single freshest track), this keeps every track's recency so callers can judge
        a playlist by the *aggregate* staleness of its tracks, not its one most-recently-played song.
        By default this uses organic history. Callers may also include generated plays
        or limit membership to a single playlist.
        """
        activity = ('SELECT identity_key,at FROM listening_activity UNION ALL '
                    'SELECT identity_key,played_at at FROM play_event_subjects WHERE is_generated=1'
                    if include_generated else 'SELECT identity_key,at FROM listening_activity')
        membership = _PL_MEMBERSHIP
        parameters = ()
        if playlist_id is not None:
            membership += " WHERE pt.playlist_id=?"
            parameters = (playlist_id,)
        rows = self.conn.execute(
            f"WITH membership AS ({membership}), "
            "latest AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key,MAX(at) at "
            f"FROM ({activity}) GROUP BY identity_key) "
            "SELECT m.pid,MAX(a.at) last FROM membership m "
            "LEFT JOIN latest a ON a.identity_key=m.ik GROUP BY m.pid,m.ik",
            parameters).fetchall()
        out: dict = {}
        for r in rows:
            out.setdefault(r["pid"], []).append(r["last"])
        return out

    @snapshot_read
    def top_tracks(self, limit=100, since=None) -> list[dict]:
        """Songs ranked by distinct account/listening days.

        `since` (unix ts) limits the calendar-day projection for a time-windowed chart.
        """
        days_cte, args = _windowed_listening_days_cte(since)
        args['limit'] = limit
        rows = self.conn.execute(
            f"WITH {days_cte}, "
            f"     names AS (SELECT identity_key,recording_id,title,artist,video_id vid,thumbnail thumb FROM ({_PLAYABLE_LIBRARY_SQL})) "
            "SELECT n.recording_id,n.title, n.artist, n.vid, n.thumb, p.c FROM window_days p JOIN names n ON n.identity_key=p.identity_key "
            "WHERE n.title <> '' ORDER BY p.c DESC, n.title LIMIT :limit",
            args).fetchall()
        return [{"recording_id": r["recording_id"], "title": r["title"], "artist": r["artist"], "video_id": r["vid"],
                 "thumbnail": r["thumb"], "plays": r["c"]} for r in rows]

    @snapshot_read
    def top_artists(self, limit=100, since=None) -> list[dict]:
        """Most-played artists from sync history: play count summed over the artist's songs."""
        days_cte, args = _windowed_listening_days_cte(since)
        args['limit'] = limit
        rows = self.conn.execute(
            f"WITH {days_cte}, "
            f"     names AS (SELECT t.identity_key,ta.artist_id,MIN(t.thumbnail) thumb FROM ({LIBRARY_TRACKS_SQL}) t "
            f"               JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id GROUP BY t.identity_key,ta.artist_id), "
            "     ranked AS (SELECT n.artist_id,SUM(p.c) total,MIN(n.thumb) thumb FROM names n "
            "                LEFT JOIN window_days p ON p.identity_key=n.identity_key GROUP BY n.artist_id "
            "                HAVING SUM(p.c)>0) "
            "SELECT a.name artist,a.id artist_id,ap.provider_id browse,n.total,n.thumb "
            "FROM ranked n JOIN artists a ON a.id=n.artist_id LEFT JOIN artist_provider_ids ap "
            "ON ap.artist_id=a.id AND ap.provider='youtube' "
            "WHERE a.name<>'' GROUP BY a.id ORDER BY n.total DESC,a.name LIMIT :limit",
            args).fetchall()
        return [{"artist": r["artist"],"artist_id":r['artist_id'],'browse':r['browse'], "plays": r["total"], "thumbnail": r["thumb"]} for r in rows]

    @snapshot_read
    def top_artist_shares(self, limit=12) -> list[tuple[str, float]]:
        """Top artists by play share normalized over all played artists in SQL."""
        rows = self.conn.execute(
            "WITH plays AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key,COUNT(*) c FROM listening_days "
            "  GROUP BY identity_key), "
            f"     names AS (SELECT t.identity_key,ta.artist_id FROM ({LIBRARY_TRACKS_SQL}) t "
            f"               JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id GROUP BY t.identity_key,ta.artist_id), "
            "     ranked AS (SELECT a.name artist,SUM(p.c) total FROM names n "
            "                JOIN plays p ON p.identity_key=n.identity_key "
            "                JOIN artists a ON a.id=n.artist_id "
            "                WHERE a.name<>'' GROUP BY a.id HAVING SUM(p.c)>0) "
            "SELECT artist,total,SUM(total) OVER () all_plays FROM ranked "
            "ORDER BY total DESC,artist LIMIT :limit",
            {"limit": limit}).fetchall()
        return [(r["artist"], r["total"] / r["all_plays"]) for r in rows if r["all_plays"]]

    @snapshot_read
    def story_activity(self, since) -> dict:
        """Recently heard story subjects, including imported plays and collaboration credits.

        Start with the bounded listening window. Repeated YouTube sources and library
        memberships must not multiply the evidence for a subject.
        """
        min_day = _day_bound(since)
        tracks = library_tracks_sql(
            where='r.identity_key IN (SELECT identity_key FROM recent)',
            include_playable=False,
        )
        rows = self.conn.execute(
            "WITH scoped_days AS ("
            "  SELECT account_id,identity_key,day FROM eligible_listening_evidence WHERE day>=:min_day GROUP BY account_id,identity_key,day"
            "), recent AS MATERIALIZED ("
            "  SELECT identity_key,COUNT(*) plays,MAX(CAST(strftime('%s',day||' 12:00:00') AS REAL)) last_played "
            "  FROM scoped_days GROUP BY identity_key"
            f"), heard AS MATERIALIZED (SELECT r.*,t.id,t.artist,t.title,t.genre FROM ({tracks}) t JOIN recent r USING(identity_key)), "
            "credits AS ("
            "  SELECT h.identity_key,h.plays,h.last_played,h.artist name,h.title,h.genre,NULL artist_id FROM heard h "
            "  UNION SELECT h.identity_key,h.plays,h.last_played,a.name,h.title,h.genre,COALESCE(a.redirect_artist_id,a.id) "
            f"  FROM heard h JOIN {self.entry_artists_table} ta ON ta.entry_id=h.id JOIN artists a ON a.id=ta.artist_id) "
            "SELECT * FROM credits ORDER BY last_played DESC,identity_key,name", {'min_day': min_day}).fetchall()
        result = {'artist': {}, 'genre': {}, 'recordings': {}, 'artist_ids': {}}
        counted = set()
        for row in rows:
            name = row['name']
            if name and row['artist_id'] is not None:
                result['artist_ids'].setdefault(name, set()).add(row['artist_id'])
            if name and ('artist', name, row['identity_key']) not in counted:
                result['recordings'].setdefault(name, []).append({
                    'key': row['identity_key'], 'title': row['title'], 'genre': row['genre']})
            for kind, name in (('artist', row['name']), ('genre', row['genre'])):
                marker = (kind, name, row['identity_key'])
                if not name or marker in counted:
                    continue
                counted.add(marker)
                evidence = result[kind].setdefault(name, {'plays': 0, 'last_played': row['last_played']})
                evidence['plays'] += row['plays']
                evidence['last_played'] = max(evidence['last_played'], row['last_played'])
        return result

    @snapshot_read
    def artist_thumbnail(self, artist) -> str | None:
        """A representative thumbnail for an artist, from any of their library tracks (or None)."""
        if not artist:
            return None
        aid = artists.lookup(self.conn,artist)
        row = self.conn.execute(
            f"SELECT t.thumbnail FROM ({LIBRARY_TRACKS_SQL}) t JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id "
            "WHERE ta.artist_id=? AND t.thumbnail IS NOT NULL AND t.thumbnail<>'' LIMIT 1", (aid,)).fetchone()
        return row["thumbnail"] if row else None

    @snapshot_read
    def genre_representative(self, genres) -> dict | None:
        """The most-played artist (with a thumbnail) among library tracks tagged with any of `genres`,
        as {artist, thumbnail}. Used to seed/illustrate a genre's 'into recently' card. None if empty."""
        genres = [g for g in (genres or []) if g]
        if not genres:
            return None
        qs = in_placeholders(genres)
        listening, names = listening_views.materialized(
            key_query='SELECT DISTINCT identity_key FROM candidates',
            needed=('eligible_listening_evidence', 'listening_days'),
        )
        row = self.conn.execute(
            f"WITH candidates AS MATERIALIZED (SELECT identity_key, artist, thumbnail FROM ({LIBRARY_TRACKS_SQL}) "
            f"WHERE genre IN ({qs}) AND artist<>'' AND thumbnail IS NOT NULL AND thumbnail<>''), "
            f"{listening}, "
            f"plays AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key, COUNT(*) c FROM {names['listening_days']} GROUP BY identity_key) "
            "SELECT t.artist artist, MIN(t.thumbnail) thumb, COALESCE(SUM(p.c),0) pl "
            "FROM candidates t LEFT JOIN plays p ON p.identity_key=t.identity_key "
            "GROUP BY t.artist ORDER BY pl DESC, t.artist LIMIT 1", genres).fetchone()
        return {"artist": row["artist"], "thumbnail": row["thumb"]} if row else None

    @contextmanager
    def story_track_rows(self, *, since, artist=None, genres=()):
        """Stream ordered candidates for a controller-owned bounded read."""
        if not (getattr(self._store, '_read_only', False)
                or getattr(self._lock, 'held_by_current_thread', False)):
            with self._store.read_view() as view:
                with type(self)(view).story_track_rows(since=since, artist=artist, genres=genres) as rows:
                    yield rows
            return
        with self._lock:
            rows = self._story_track_rows(since=since, artist=artist, genres=genres)
            try:
                yield (dict(row) for row in rows) if rows is not None else iter(())
            finally:
                if rows is not None:
                    rows.close()

    def _story_track_rows(self, *, since, artist, genres):
        if artist:
            aid = artists.lookup(self.conn, artist)
            if aid is None:
                return None
            credited = library_tracks_sql(
                where=f'r.id IN (SELECT e.recording_id FROM {self.entry_artists_table} ta '
                      'JOIN track_sources e ON e.id=ta.entry_id WHERE ta.artist_id=?)',
            )
            candidates = playable_tracks_sql(credited)
            params = [aid]
        elif genres:
            placeholders = in_placeholders(genres)
            candidates = f'SELECT * FROM ({_PLAYABLE_LIBRARY_SQL}) WHERE genre IN ({placeholders})'
            params = list(genres)
        else:
            return None
        min_day = _day_bound(since)
        listening, names = listening_views.materialized(
            key_query='SELECT DISTINCT identity_key FROM candidates',
            needed=('eligible_listening_evidence', 'listening_days'),
        )
        return self.conn.execute(
            f'WITH candidates AS MATERIALIZED ({candidates}), '
            f'{listening}, '
            'plays AS MATERIALIZED (SELECT CAST(d.identity_key AS TEXT) identity_key, '
            'COUNT(*) FILTER (WHERE d.day>=?) recent_plays,MAX(d.day_ts) last_played '
            f"FROM {names['listening_days']} d GROUP BY d.identity_key) "
            'SELECT t.identity_key key,t.title,t.artist,t.video_id,t.thumbnail,t.genre, '
            'COALESCE(hi.recent_plays,0) recent_plays,hi.last_played '
            'FROM candidates t LEFT JOIN plays hi ON hi.identity_key=t.identity_key '
            "WHERE t.title<>'' "
            'ORDER BY recent_plays DESC,last_played DESC,LOWER(t.title),t.identity_key',
            [*params, min_day])

    @snapshot_read
    def playlist_tracks_detail(self, playlist_id) -> list[dict]:
        """Full per-track detail for our own playlist view (in playlist order)."""
        return self._playlist_details('i.playlist_id=?', playlist_id)

    def _playlist_details(self, condition, value):
        available = playable_source_sql('source')
        requested = 'SELECT DISTINCT recording_id FROM entries'
        ctes = f'''entries AS MATERIALIZED (
            SELECT i.id occurrence_id,i.position,display.id,s.video_id,saved.id recording_id,
                   saved.identity_key,saved.effective_title title,saved.effective_artist artist,
                   display.effective_orig_title orig_title,display.effective_orig_artist orig_artist,
                   display.effective_album album,display.effective_album_browse_id album_browse_id,
                   display.effective_duration_s duration_s,display.effective_thumbnail thumbnail,
                   display.effective_mb_year mb_year,COALESCE(g.name,saved.effective_unresolved_genre) genre
            {_PLAYLIST_DISPLAY_SQL}
            WHERE {condition}
        ), {_page_track_ctes(requested)},
        playable AS MATERIALIZED (
            SELECT source.recording_id,MAX({available}) available
            FROM requested_recordings requested
            CROSS JOIN track_sources source ON source.recording_id=requested.recording_id
            GROUP BY source.recording_id
        )'''
        return self._with_artist_credits(self._tracks_detail(
            'LEFT JOIN playable ON playable.recording_id=t.recording_id ORDER BY t.position',
            (value,), occurrence='t.occurrence_id', availability='COALESCE(playable.available,0)',
            ctes=ctes, table='entries'))

    @snapshot_read
    def playlist_track_cells(self, playlist_id) -> list[dict]:
        """Minimal track fields for playlist cell polling and feedback version checks."""
        rows = self.conn.execute(
            f"""SELECT s.video_id,saved.identity_key,COALESCE(g.name,saved.effective_unresolved_genre) genre,
                       display.effective_mb_year mb_year
                {_PLAYLIST_DISPLAY_SQL}
                WHERE i.playlist_id=? ORDER BY i.position""",
            (playlist_id,),
        ).fetchall()
        return [{
            'video_id': r['video_id'],
            'identity_key': r['identity_key'],
            'genre': r['genre'] or '',
            'year': r['mb_year'] or '',
        } for r in rows]

    @snapshot_read
    def playlist_track_headers(self, playlist_id) -> list[dict]:
        """Lightweight track fields for playlist sharing and generated title headings."""
        rows = self.conn.execute(
            """SELECT t.video_id, t.identity_key, t.title, t.artist, t.duration_s, t.genre, t.mb_year
               FROM playlist_items pt
               JOIN catalog_tracks t ON t.id=pt.track_source_id
               WHERE pt.playlist_id=?
               ORDER BY pt.position""",
            (playlist_id,),
        ).fetchall()
        return [{
            'video_id': r['video_id'],
            'identity_key': r['identity_key'],
            'title': r['title'],
            'artist': r['artist'],
            'duration': r['duration_s'],
            'genre': r['genre'] or '',
            'year': r['mb_year'] or '',
        } for r in rows]

    @snapshot_read
    def playlist_track_basic(self, playlist_id, video_id):
        """Single playable track lookup for TV playback telemetry events."""
        available = playable_source_sql('source')
        row = self.conn.execute(
            f"""SELECT t.video_id, t.title, t.artist, t.duration_s AS duration,
                       EXISTS(SELECT 1 FROM track_sources source
                              WHERE source.recording_id=t.recording_id AND ({available})) AS available
                FROM playlist_items pt
                JOIN catalog_tracks t ON t.id=pt.track_source_id
                WHERE pt.playlist_id=? AND t.video_id=?
                ORDER BY pt.position, pt.id
                LIMIT 1""",
            (playlist_id, video_id),
        ).fetchone()
        return dict(row) if row is not None else None

    @snapshot_read
    def tv_playlist_tracks(self, playlist_id) -> list[dict]:
        """Lightweight playlist track listing for TV playlist views."""
        available = playable_source_sql('source')
        requested = '''SELECT DISTINCT source.recording_id FROM playlist_items item
            JOIN track_sources source ON source.id=item.track_source_id WHERE item.playlist_id=?'''
        rows = self.conn.execute(
            f"""WITH requested_recordings AS MATERIALIZED ({requested}),
            {rating_cte(selected=True)},
            playable AS MATERIALIZED (
                SELECT source.recording_id, MAX({available}) available
                FROM requested_recordings requested
                CROSS JOIN track_sources source ON source.recording_id=requested.recording_id
                GROUP BY source.recording_id
            )
            SELECT t.id track_id, t.video_id, t.recording_id, t.identity_key, t.title, t.artist,
                   t.duration_s AS duration, COALESCE(playable.available,0) AS available,
                   t.thumbnail, {LIKED} liked
            FROM catalog_tracks t {RATING_JOIN}
            JOIN playlist_items pt ON pt.track_source_id=t.id
            LEFT JOIN playable ON playable.recording_id=t.recording_id
            WHERE pt.playlist_id=?
            ORDER BY pt.position""",
            (playlist_id, playlist_id),
        ).fetchall()
        return [{
            'track_id': r['track_id'],
            'video_id': r['video_id'],
            'recording_id': r['recording_id'],
            'identity_key': r['identity_key'],
            'title': r['title'],
            'artist': r['artist'],
            'duration': r['duration'],
            'available': r['available'],
            'thumbnail': r['thumbnail'],
            'liked': bool(r['liked']),
        } for r in rows]

    @snapshot_read
    def playlist_track_detail(self, playlist_id, video_id):
        """Single-row playlist detail plus 1-based position index (avoids scanning the full playlist)."""
        match = self.conn.execute(
            """SELECT pt.id,
                      (SELECT COUNT(*) FROM playlist_items p2
                       WHERE p2.playlist_id=pt.playlist_id
                         AND (p2.position < pt.position OR (p2.position = pt.position AND p2.id <= pt.id))) AS idx
               FROM playlist_items pt
               JOIN track_sources t ON t.id=pt.track_source_id
               WHERE pt.playlist_id=? AND t.video_id=?
               ORDER BY pt.position, pt.id
               LIMIT 1""",
            (playlist_id, video_id),
        ).fetchone()
        if match is None:
            return None
        rows = self._playlist_details('i.id=?', match['id'])
        return (int(match['idx']), rows[0]) if rows else None

    def _with_artist_credits(self, rows):
        """Each row carries its artist links, so a page needs no per-row lookup."""
        credits = artists.entry_credits(self.conn, self.entry_artists_table,
                                        [row['track_id'] for row in rows if row['track_id'] is not None])
        return [{**row, 'artist_credits': credits.get(row['track_id'])} for row in rows]

    @snapshot_read
    def video_tracks_detail(self, video_ids) -> list[dict]:
        """Catalog detail in the requested order, independent of playlist membership."""
        if not video_ids:
            return []
        marks = in_placeholders(video_ids)
        tracks = self._tracks_detail(f"WHERE t.video_id IN ({marks})", tuple(video_ids))
        by_video = {t["video_id"]: t for t in tracks}
        return [by_video[video] for video in video_ids if video in by_video]

    @snapshot_read
    def track_play_counts(self, recording_ids, video_ids):
        """One local read for the visible rows, regardless of playback storage."""
        predicates, params = [], []
        for column, values in (('t.recording_id', recording_ids), ('t.video_id', video_ids)):
            if values:
                predicates.append(column + ' IN (' + in_placeholders(values) + ')')
                params.extend(values)
        if not predicates:
            return {'recordings': {}, 'plays': {}}
        rows = self.conn.execute(f'''WITH requested_sources AS MATERIALIZED (
                SELECT t.recording_id,t.video_id,r.identity_key FROM track_sources t
                JOIN recordings r ON r.id=t.recording_id WHERE {' OR '.join(predicates)}
            ), requested_recordings AS (SELECT DISTINCT recording_id FROM requested_sources),
            {_display_play_counts_cte(selected=True)}
            SELECT t.recording_id,t.video_id,COALESCE(p.plays,0) plays
            FROM requested_sources t LEFT JOIN play_counts p ON p.identity_key=t.identity_key''', params).fetchall()
        return {'recordings': {str(row['recording_id']): row['plays'] for row in rows},
                'plays': {**dict.fromkeys(video_ids, 0),
                          **{row['video_id']: row['plays'] for row in rows if row['video_id']}}}

    @snapshot_read
    def registered_album_tracks(self, local_ids):
        """Read one metadata row per registered recording, including offline files."""
        if not local_ids:
            return []
        marks = in_placeholders(local_ids)
        available = playable_source_sql('s')
        ctes = f'''requested_sources AS MATERIALIZED (
            SELECT s.id,s.recording_id,anchor.local_id,({available}) available,
                ROW_NUMBER() OVER (PARTITION BY anchor.local_id
                ORDER BY ({available}) DESC,s.playback_preferred DESC,s.id) choice
            FROM track_sources anchor JOIN track_sources s ON s.recording_id=anchor.recording_id
            WHERE anchor.source_type='local' AND anchor.local_id IN ({marks})
        ), chosen AS MATERIALIZED (SELECT * FROM requested_sources WHERE choice=1),
        requested_recordings AS (SELECT DISTINCT recording_id FROM chosen),
        {rating_cte(selected=True)},
        {_display_play_counts_cte(selected=True)}'''
        rows = self._tracks_detail('JOIN chosen ON chosen.id=t.id', tuple(local_ids), occurrence='chosen.local_id',
                                   availability='chosen.available', ctes=ctes)
        return [{**row, 'requested_local_id': row['occurrence_id']} for row in rows]

    def _tracks_detail(self, selection, params, *, occurrence='NULL', availability='t.available', ctes=None,
                       table='catalog_tracks'):
        if ctes is None:
            ctes = f'{RATING_CTE},{_display_play_counts_cte()}'
        rows = self.conn.execute(
            f"WITH {ctes} "
            f"SELECT {occurrence} occurrence_id,t.id tid, t.video_id vid, t.recording_id, t.identity_key ikey, t.title, t.artist, t.orig_title otitle, t.orig_artist oartist, t.album, t.album_browse_id abrowse, "
            f"       t.duration_s dur, {availability} avail, t.thumbnail thumb, t.genre, t.mb_year, "
            "       COALESCE(pc.plays,0) plays, "
            "       COALESCE(rr.status,'INDIFFERENT') rating_status, "
            f"      {LIKED} liked "
            f"FROM {table} t {RATING_JOIN} LEFT JOIN play_counts pc ON pc.identity_key=t.identity_key " + selection, params).fetchall()
        album_browse_ids = track_album_browse_ids(self.conn, self.album_tracks_table,
            [r['tid'] for r in rows if not r['abrowse'] and r['album']])
        return [{"occurrence_id": r['occurrence_id'], "track_id": r["tid"], "video_id": r["vid"], "recording_id": r["recording_id"],
                 "identity_key": r["ikey"], "title": r["title"], "artist": r["artist"],
                 "title_edited": bool(r["otitle"] is not None and r["title"] != r["otitle"]),
                 "artist_edited": bool(r["oartist"] is not None and r["artist"] != r["oartist"]),
                 "album": r["album"] or "", "album_browse": r["abrowse"] or album_browse_ids.get(r['tid']), "duration": r["dur"],
                 "available": r["avail"], "thumbnail": r["thumb"], "plays": r["plays"], "liked": bool(r["liked"]),
                 "rating_status": r['rating_status'],
                 "genre": r["genre"] or "", "year": r["mb_year"] or ""} for r in rows]

    @snapshot_read
    def album_tracks_detail(self, album_browse_id) -> list[dict]:
        """Published release occurrences, or incidental evidence before publication.

        Keep one row per occurrence even when no catalog source is available.
        Incidental observations remain evidence without extending a complete release.
        """
        published = self.conn.execute(
            "SELECT a.current_tracklist_id FROM album_provider_ids p JOIN albums a ON a.id=p.album_id "
            "JOIN album_tracklists t ON t.id=a.current_tracklist_id "
            "WHERE p.provider IN ('youtube','local') AND p.provider_id=? "
            # A list of owned files cannot stand in for a YouTube release.
            "AND (t.provider='youtube' OR NOT EXISTS(SELECT 1 FROM album_provider_ids y "
            "WHERE y.album_id=a.id AND y.provider='youtube'))", (album_browse_id,)).fetchone()
        if published:
            requested = ("SELECT DISTINCT o.recording_id FROM album_provider_ids p JOIN albums a ON a.id=p.album_id "
                         "JOIN album_track_occurrences o ON o.tracklist_id=a.current_tracklist_id "
                         "WHERE p.provider IN ('youtube','local') AND p.provider_id=?")
            rows = self.conn.execute(
                f"WITH {_page_track_ctes(requested)} "
                "SELECT t.id tid,coalesce(t.video_id,'') vid,coalesce(o.recording_id,t.recording_id) recording_id, "
                "coalesce(t.title,o.captured_title,CASE WHEN o.resolution_status='unavailable' "
                "THEN 'Unavailable track' ELSE 'Unresolved track' END) title, "
                "coalesce(t.artist,o.captured_credit,a.artist,'') artist,a.title album,p.provider_id abrowse, "
                "t.duration_s dur,CASE WHEN o.resolution_status='unavailable' THEN 0 "
                "WHEN choice_source.source_type='local' THEN choice_source.available ELSE t.available END avail, "
                "coalesce(t.thumbnail,a.thumbnail) thumb,t.genre,t.mb_year, "
                f"{_TRACK_PLAYS} plays, "
                "COALESCE(rr.status,'INDIFFERENT') rating_status, "
                f"{LIKED} liked FROM album_provider_ids p JOIN albums a ON a.id=p.album_id "
                "JOIN album_track_occurrences o ON o.tracklist_id=a.current_tracklist_id "
                "LEFT JOIN catalog_tracks t ON t.id=COALESCE((SELECT exact.id FROM catalog_tracks exact "
                "JOIN track_sources es ON es.id=exact.id WHERE exact.recording_id=o.recording_id "
                "AND (es.video_id=o.raw_source_ref OR es.local_id=o.raw_source_ref) "
                "AND CASE WHEN es.source_type='local' THEN es.available "
                "ELSE COALESCE(exact.available,1) END=1 "
                "LIMIT 1), (SELECT choice.id FROM catalog_tracks choice "
                "JOIN track_sources s ON s.id=choice.id WHERE choice.recording_id=o.recording_id "
                "ORDER BY CASE WHEN s.source_type='local' THEN s.available ELSE choice.available END DESC, "
                "s.playback_preferred DESC,choice.id LIMIT 1)) "
                "LEFT JOIN track_sources choice_source ON choice_source.id=t.id "
                f"{RATING_JOIN} "
                "WHERE p.provider IN ('youtube','local') AND p.provider_id=? ORDER BY o.position IS NULL,o.position,o.id",
                (album_browse_id, album_browse_id)).fetchall()
        else:
            requested = ("SELECT DISTINCT source.recording_id FROM album_provider_ids p "
                         f"JOIN {self.album_tracks_table} at ON at.album_id=p.album_id "
                         "JOIN track_sources source ON source.id=at.entry_id "
                         "WHERE p.provider IN ('youtube','local') AND p.provider_id=?")
            rows = self.conn.execute(
                f"WITH {_page_track_ctes(requested)} "
                "SELECT t.id tid,t.video_id vid,t.recording_id,t.title,t.artist,a.title album,p.provider_id abrowse, "
                "       t.duration_s dur, CASE WHEN source.source_type='local' THEN source.available "
                "       ELSE t.available END avail, t.thumbnail thumb, t.genre, t.mb_year, "
                f"       {_TRACK_PLAYS} plays, "
                "       COALESCE(rr.status,'INDIFFERENT') rating_status, "
                f"      {LIKED} liked "
                f"FROM album_provider_ids p JOIN albums a ON a.id=p.album_id JOIN {self.album_tracks_table} at ON at.album_id=a.id "
                "JOIN catalog_tracks t ON t.id=at.entry_id JOIN track_sources source ON source.id=t.id "
                f"{RATING_JOIN} "
                "WHERE p.provider IN ('youtube','local') AND p.provider_id=? "
                "ORDER BY at.position IS NULL,at.position,abs(at.id)", (album_browse_id, album_browse_id)).fetchall()
            # Several observed sources of one recording are one song.
            first = {}
            for r in rows:
                first.setdefault(r['recording_id'], r)
            rows = list(first.values())
        return self._with_artist_credits([
                {"track_id": r["tid"], "video_id": r["vid"], "recording_id": r['recording_id'], "title": r["title"], "artist": r["artist"], "album": r["album"] or "",
                 "album_browse": r["abrowse"], "duration": r["dur"], "available": r["avail"],
                 "thumbnail": r["thumb"], "plays": r["plays"], "liked": bool(r["liked"]),
                 "rating_status": r['rating_status'],
                 "genre": r["genre"] or "", "year": r["mb_year"] or ""} for r in rows])

    @snapshot_read
    def artist_songs(self, artist, browse_id=None) -> list[dict]:
        """An artist's stored library songs: play count + which playlists hold each."""
        from yt_playlist.repos import artist_catalog as artists
        aid = artists.lookup(self.conn,artist)
        if browse_id:
            ref = self.conn.execute("SELECT artist_id FROM artist_provider_ids WHERE provider='youtube' AND provider_id=?", (browse_id,)).fetchone()
            if ref:
                aid = ref[0]
        artist_filter = f't.id IN (SELECT ta.entry_id FROM {self.entry_artists_table} ta WHERE ta.artist_id=?)'
        params = [aid]
        eligible = playable_tracks_sql(f'SELECT t.* FROM ({LIBRARY_TRACKS_SQL}) t WHERE {artist_filter}')
        listening, names = listening_views.materialized(key_query='SELECT DISTINCT identity_key FROM songs')
        songs = self.conn.execute(
            f"WITH songs AS MATERIALIZED ({eligible}), "
            "requested_recordings AS MATERIALIZED (SELECT DISTINCT recording_id FROM songs), "
            f"{rating_cte(selected=True)}, {listening} "
            "SELECT t.id tid,t.recording_id,t.identity_key key,t.title,t.album,t.video_id vid, "
            "       t.duration_s dur,t.thumbnail thumb,t.album_browse_id abrowse, "
            "       COALESCE(pc.plays,0) plays, "
            "       COALESCE(rr.status,'INDIFFERENT') rating_status, "
            f"      {LIKED} liked "
            f"FROM songs t {RATING_JOIN} LEFT JOIN {names['listening_day_counts']} pc "
            "ON pc.identity_key=t.identity_key ORDER BY t.id", params).fetchall()
        membership = self.conn.execute(
            "SELECT DISTINCT t.identity_key key,pl.id,pl.title title,pl.provider_playlist_id ytm FROM catalog_tracks t "
            "JOIN playlist_tracks pt ON pt.track_id=t.id JOIN active_playlists pl ON pl.id=pt.playlist_id "
            f"WHERE {artist_filter}", params).fetchall()
        by_key = {}
        for r in membership:
            by_key.setdefault(r["key"], []).append({"id": r['id'], "title": r["title"], "ytm": r["ytm"]})
        album_browse_ids = track_album_browse_ids(self.conn, self.album_tracks_table,
            [row['tid'] for row in songs if not row['abrowse'] and row['album']])
        out = [{"recording_id": r['recording_id'], "title": r["title"], "album": r["album"] or "", "video_id": r["vid"],
                "duration": r["dur"], "plays": r["plays"], "thumbnail": r["thumb"],
                "album_browse": r["abrowse"] or album_browse_ids.get(r['tid']), "liked": bool(r["liked"]),
                "rating_status": r['rating_status'],
                "playlists": sorted(by_key.get(r["key"], []), key=lambda p: p["title"].lower())}
               for r in songs]
        out.sort(key=lambda s: (-s["plays"], (s["title"] or "").lower()))
        return out
