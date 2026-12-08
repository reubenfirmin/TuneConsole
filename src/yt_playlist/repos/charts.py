"""ChartsRepo: play-history statistics for the charts / artist / playlist UI pages
(most-played songs and artists, per-playlist listen stats, and per-track detail views).
"""
from contextlib import contextmanager

from yt_playlist.repos.rating_queries import LIKED, RATING_CTE, RATING_JOIN, rating_cte
from yt_playlist.repos.base import Repo, synchronized, snapshot_read
from yt_playlist.repos import listening_views
from yt_playlist.repos.album_navigation import track_album_browse_ids
from yt_playlist.repos import artist_catalog as artists
from yt_playlist.repos.catalog_query import is_playable_sql, playable_tracks_sql, playable_source_sql
from yt_playlist.repos.recording_library import TRACKS_SQL as LIBRARY_TRACKS_SQL, library_tracks_sql
from yt_playlist.core.sql import in_placeholders

_PLAYABLE_LIBRARY_SQL = playable_tracks_sql(LIBRARY_TRACKS_SQL)

# Per-identity category expression for the non-playlist ticker dimensions. Each picks one
# representative value per identity_key (duplicate YouTube sources of a song collapse to one), and
# yields NULL for untagged songs so they drop out of the distribution rather than bucketing
# as ''. `year` floors the 4-digit mb_year to its decade ("1995" -> "1990").
_CAT_EXPR = {
    "genre": "MIN(NULLIF(genre,''))",
    # year: take the first 4 chars of mb_year (substr ...,1,4); GLOB '[0-9]x4' gates it to a real
    # 4-digit year (else CASE yields NULL -> dropped); CAST to INTEGER, //10*10 floors to the decade,
    # CAST back to TEXT so it shares the string category column with the other dimensions.
    "year": ("CASE WHEN substr(MIN(NULLIF(mb_year,'')),1,4) GLOB '[0-9][0-9][0-9][0-9]' "
             "THEN CAST(CAST(substr(MIN(NULLIF(mb_year,'')),1,4) AS INTEGER)/10*10 AS TEXT) "
             "END"),
}
# Distinct (song, playlist) membership: dedups dup track rows so a play counts once per playlist.
_PL_MEMBERSHIP = ("SELECT DISTINCT t.identity_key ik, pt.playlist_id pid "
                  "FROM catalog_tracks t JOIN playlist_tracks pt ON pt.track_id=t.id")
_ALBUM_MEMBERSHIP = ("SELECT DISTINCT t.identity_key ik,at.album_id aid "
                     f"FROM ({LIBRARY_TRACKS_SQL}) t JOIN {{tracks}} at ON at.entry_id=t.id "
                     "WHERE EXISTS (SELECT 1 FROM album_provider_ids p WHERE p.album_id=at.album_id "
                     "AND p.is_primary=1 AND p.provider IN ('youtube','local'))")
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


def _playlist_playback_ctes(*, observations_filter='', playlist_filter=''):
    return f"""
        WITH observations AS (
            SELECT account_id,played_at at,playlist_ytm_id context,membership_ref_id FROM play_events
            UNION
            SELECT account_id,at,playlist_ytm_id,NULL FROM player_events
            WHERE video_id IS NOT NULL
            AND CASE WHEN json_valid(payload) THEN
                COALESCE(json_extract(payload,'$.muted'),0)=0
                AND COALESCE(json_extract(payload,'$.tabMuted'),0)=0
                AND COALESCE(json_extract(payload,'$.paused'),0)=0
                AND COALESCE(json_extract(payload,'$.volume'),1)>0
                ELSE 1 END
            AND ((kind='tick' AND position>0) OR
                 (kind='state' AND CASE WHEN json_valid(payload)
                     THEN json_extract(payload,'$.state') END='playing'))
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


def _playlist_session_ctes():
    """Use the same attributed session boundaries for listing and chart counts."""
    return f"""
        {_playlist_playback_ctes()}, attributed AS (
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
    @snapshot_read
    def ticker_thumbnails(self, dimension) -> dict:
        """Local artwork for chart categories, in one query per dimension."""
        if dimension == "artist":
            rows = self.conn.execute(
                f"SELECT '@artist:'||ta.artist_id cat,MIN(NULLIF(t.thumbnail,'')) thumbnail "
                f"FROM ({LIBRARY_TRACKS_SQL}) t JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id "
                "GROUP BY ta.artist_id").fetchall()
        elif dimension == "album":
            rows = self.conn.execute(
                "SELECT '@album:'||a.id cat,COALESCE(NULLIF(a.thumbnail,''),MIN(NULLIF(t.thumbnail,''))) thumbnail "
                f"FROM albums a JOIN {self.album_tracks_table} at ON at.album_id=a.id JOIN ({LIBRARY_TRACKS_SQL}) t ON t.id=at.entry_id "
                "GROUP BY a.id").fetchall()
        elif dimension == "playlist":
            rows = self.conn.execute(
                "SELECT '@playlist:'||p.id cat, COALESCE(MIN(NULLIF(p.thumbnail,'')), "
                "MIN(NULLIF(t.thumbnail,''))) thumbnail FROM active_playlists p "
                "LEFT JOIN playlist_tracks pt ON pt.playlist_id=p.id "
                "LEFT JOIN catalog_tracks t ON t.id=pt.track_id GROUP BY p.id").fetchall()
        else:
            raise ValueError(f"No ticker artwork for dimension: {dimension}")
        return {r["cat"]: r["thumbnail"] for r in rows if r["thumbnail"]}

    @synchronized
    def album_browse_ids(self) -> dict:
        """Chart release keys to a browsable source, preferring YouTube when present."""
        rows = self.conn.execute(
            "SELECT '@album:'||a.id k,COALESCE(y.provider_id,l.provider_id) b FROM albums a "
            "LEFT JOIN album_provider_ids y ON y.album_id=a.id AND y.provider='youtube' AND y.is_primary=1 "
            "LEFT JOIN album_provider_ids l ON l.album_id=a.id AND l.provider='local' AND l.is_primary=1 "
            "WHERE COALESCE(y.provider_id,l.provider_id) IS NOT NULL AND EXISTS "
            f"(SELECT 1 FROM {self.album_tracks_table} at JOIN ({LIBRARY_TRACKS_SQL}) t ON t.id=at.entry_id WHERE at.album_id=a.id)").fetchall()
        return {r['k']:r['b'] for r in rows}

    @synchronized
    def album_labels(self):
        return {f'@album:{r[0]}':r[1] for r in self.conn.execute(
            "SELECT a.id,a.title FROM albums a WHERE EXISTS ("
            "SELECT 1 FROM album_provider_ids p WHERE p.album_id=a.id "
            "AND p.is_primary=1 AND p.provider IN ('youtube','local'))")}

    @synchronized
    def artist_labels(self):
        return {f'@artist:{row[0]}': row[1] for row in self.conn.execute('SELECT id,name FROM artists')}

    @synchronized
    def playlist_labels(self):
        """Playlist titles are presentation labels; local IDs retain account scope."""
        return {f'@playlist:{r[0]}': r[1] for r in self.conn.execute(
            "SELECT id,title FROM active_playlists")}

    @snapshot_read
    def history_bounds(self) -> tuple:
        """(earliest, latest) snapshot taken_at across all sync history, or (None, None) if empty.
        Lets the ticker size its candle periods to how much history actually exists."""
        r = self.conn.execute(
            "SELECT MIN(day_ts) lo,MAX(day_ts) hi FROM listening_days").fetchone()
        if r is None or r["lo"] is None:
            return (None, None)
        return (r["lo"], r["hi"])

    @snapshot_read
    def corpus_distribution(self, dimension) -> dict:
        """Library composition for a ticker dimension: {category: song_count}, counted per
        distinct identity_key (one song = one unit) so it's comparable with listen_distribution.

        dimension: 'genre' | 'year' | 'album' | 'playlist'. Untagged songs are excluded.
        Playlist counts a song once per playlist it belongs to (memberships sum > #songs).
        """
        if dimension == "playlist":
            rows = self.conn.execute(
                f"WITH pl AS ({_PL_MEMBERSHIP}) "
                "SELECT '@playlist:'||p.id cat, COUNT(DISTINCT pl.ik) c "
                "FROM pl JOIN active_playlists p ON p.id=pl.pid GROUP BY p.id").fetchall()
        elif dimension == 'album':
            rows = self.conn.execute(
                f"WITH membership AS ({_ALBUM_MEMBERSHIP.format(tracks=self.album_tracks_table)}) "
                "SELECT '@album:'||aid cat,COUNT(*) c FROM membership GROUP BY aid").fetchall()
        elif dimension == 'artist':
            rows = self.conn.execute(
                f"SELECT '@artist:'||ta.artist_id cat,COUNT(DISTINCT t.identity_key) c "
                f"FROM ({LIBRARY_TRACKS_SQL}) t JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id "
                "GROUP BY ta.artist_id").fetchall()
        else:
            rows = self.conn.execute(
                f"WITH ident AS (SELECT identity_key, {_CAT_EXPR[dimension]} cat "
                f"FROM ({LIBRARY_TRACKS_SQL}) GROUP BY identity_key) "
                "SELECT cat, COUNT(*) c FROM ident WHERE cat IS NOT NULL GROUP BY cat").fetchall()
        return {r["cat"]: r["c"] for r in rows}

    @snapshot_read
    def listen_distribution(self, dimension, since=None, until=None) -> dict:
        """History items per category in a time window: {category: count}, one item
        appearance whose snapshot taken_at is in [since, until) (None bound = open that side).
        Playlist sessions use playlist_session_starts instead of song membership.
        """
        bounds = "(:since IS NULL OR hi.day_ts>=:since) AND (:until IS NULL OR hi.day_ts<:until)"
        args = {"since": since, "until": until}
        if dimension == 'album':
            rows = self.conn.execute(
                f"WITH membership AS ({_ALBUM_MEMBERSHIP.format(tracks=self.album_tracks_table)}) "
                "SELECT '@album:'||m.aid cat,COUNT(*) c FROM listening_days hi "
                "JOIN membership m ON m.ik=hi.identity_key "
                f"WHERE {bounds} GROUP BY m.aid",args).fetchall()
        elif dimension == 'artist':
            rows = self.conn.execute(
                f"WITH membership AS (SELECT DISTINCT t.identity_key,ta.artist_id FROM ({LIBRARY_TRACKS_SQL}) t "
                f"JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id) "
                "SELECT '@artist:'||m.artist_id cat,COUNT(*) c FROM listening_days hi "
                "JOIN membership m ON m.identity_key=hi.identity_key "
                f"WHERE {bounds} GROUP BY m.artist_id", args).fetchall()
        else:
            rows = self.conn.execute(
                f"WITH ident AS (SELECT identity_key, {_CAT_EXPR[dimension]} cat "
                f"FROM ({LIBRARY_TRACKS_SQL}) GROUP BY identity_key) "
                "SELECT i.cat, COUNT(*) c "
                "FROM listening_days hi "
                "JOIN ident i ON i.identity_key=hi.identity_key "
                f"WHERE i.cat IS NOT NULL AND {bounds} "
                "GROUP BY i.cat", args).fetchall()
        return {r["cat"]: r["c"] for r in rows}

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
    def playlist_session_starts(self, *, gap_seconds):
        """One account-scoped, audible playlist start per listening session."""
        rows = self.conn.execute(f"""
            {_playlist_session_ctes()}
            SELECT pid,at FROM marked WHERE pid IS NOT NULL AND session_start=1
            ORDER BY at,pid
        """, {'gap_seconds': gap_seconds}).fetchall()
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
        rows = self.conn.execute(
            "WITH plays AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key,COUNT(*) c FROM listening_days "
            "  WHERE (:since IS NULL OR day_ts>=:since) GROUP BY identity_key), "
            f"     names AS (SELECT identity_key,recording_id,title,artist,video_id vid,thumbnail thumb FROM ({_PLAYABLE_LIBRARY_SQL})) "
            "SELECT n.recording_id,n.title, n.artist, n.vid, n.thumb, p.c FROM plays p JOIN names n ON n.identity_key=p.identity_key "
            "WHERE n.title <> '' ORDER BY p.c DESC, n.title LIMIT :limit",
            {"since": since, "limit": limit}).fetchall()
        return [{"recording_id": r["recording_id"], "title": r["title"], "artist": r["artist"], "video_id": r["vid"],
                 "thumbnail": r["thumb"], "plays": r["c"]} for r in rows]

    @snapshot_read
    def top_artists(self, limit=100, since=None) -> list[dict]:
        """Most-played artists from sync history: play count summed over the artist's songs."""
        rows = self.conn.execute(
            "WITH plays AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key,COUNT(*) c FROM listening_days "
            "  WHERE (:since IS NULL OR day_ts>=:since) GROUP BY identity_key), "
            f"     names AS (SELECT t.identity_key,ta.artist_id,MIN(t.thumbnail) thumb FROM ({LIBRARY_TRACKS_SQL}) t "
            f"               JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id GROUP BY t.identity_key,ta.artist_id), "
            "     ranked AS (SELECT n.artist_id,SUM(p.c) total,MIN(n.thumb) thumb FROM names n "
            "                LEFT JOIN plays p ON p.identity_key=n.identity_key GROUP BY n.artist_id "
            "                HAVING SUM(p.c)>0) "
            "SELECT a.name artist,a.id artist_id,ap.provider_id browse,n.total,n.thumb "
            "FROM ranked n JOIN artists a ON a.id=n.artist_id LEFT JOIN artist_provider_ids ap "
            "ON ap.artist_id=a.id AND ap.provider='youtube' "
            "WHERE a.name<>'' GROUP BY a.id ORDER BY n.total DESC,a.name LIMIT :limit",
            {"since": since, "limit": limit}).fetchall()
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

    @synchronized
    def story_activity(self, since) -> dict:
        """Recently heard story subjects, including imported plays and collaboration credits.

        Start with the bounded listening window. Repeated YouTube sources and library
        memberships must not multiply the evidence for a subject.
        """
        tracks = library_tracks_sql(
            where='r.identity_key IN (SELECT identity_key FROM recent)',
            include_playable=False,
        )
        rows = self.conn.execute(
            "WITH recent AS MATERIALIZED (SELECT identity_key,COUNT(*) plays,MAX(day_ts) last_played "
            "  FROM listening_days WHERE day_ts>=? GROUP BY identity_key), "
            f"heard AS MATERIALIZED (SELECT r.*,t.id,t.artist,t.title,t.genre FROM ({tracks}) t JOIN recent r USING(identity_key)), "
            "credits AS ("
            "  SELECT h.identity_key,h.plays,h.last_played,h.artist name,h.title,h.genre,NULL artist_id FROM heard h "
            "  UNION SELECT h.identity_key,h.plays,h.last_played,a.name,h.title,h.genre,COALESCE(a.redirect_artist_id,a.id) "
            f"  FROM heard h JOIN {self.entry_artists_table} ta ON ta.entry_id=h.id JOIN artists a ON a.id=ta.artist_id) "
            "SELECT * FROM credits ORDER BY last_played DESC,identity_key,name", (since,)).fetchall()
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

    @synchronized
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
        row = self.conn.execute(
            "WITH plays AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key, "
            "COUNT(*) c FROM listening_days GROUP BY identity_key) "
            "SELECT t.artist artist, MIN(t.thumbnail) thumb, COALESCE(SUM(p.c),0) pl "
            f"FROM ({LIBRARY_TRACKS_SQL}) t LEFT JOIN plays p ON p.identity_key=t.identity_key "
            f"WHERE t.genre IN ({qs}) AND t.artist<>'' AND t.thumbnail IS NOT NULL AND t.thumbnail<>'' "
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

    @synchronized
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
        return self.conn.execute(
            f'WITH candidates AS MATERIALIZED ({candidates}), '
            'plays AS MATERIALIZED (SELECT CAST(d.identity_key AS TEXT) identity_key, '
            'COUNT(*) FILTER (WHERE day_ts>=?) recent_plays,MAX(day_ts) last_played '
            'FROM listening_days d JOIN candidates c USING(identity_key) GROUP BY d.identity_key) '
            'SELECT t.identity_key key,t.title,t.artist,t.video_id,t.thumbnail,t.genre, '
            'COALESCE(hi.recent_plays,0) recent_plays,hi.last_played '
            'FROM candidates t LEFT JOIN plays hi ON hi.identity_key=t.identity_key '
            "WHERE t.title<>'' "
            'ORDER BY recent_plays DESC,last_played DESC,LOWER(t.title),t.identity_key',
            [*params, since])

    @snapshot_read
    def playlist_tracks_detail(self, playlist_id) -> list[dict]:
        """Full per-track detail for our own playlist view (in playlist order)."""
        available = playable_source_sql('source')
        requested = '''SELECT DISTINCT source.recording_id FROM playlist_items item
            JOIN track_sources source ON source.id=item.track_source_id WHERE item.playlist_id=?'''
        ctes = f'''{_page_track_ctes(requested)},
        playable AS MATERIALIZED (
            SELECT source.recording_id,MAX({available}) available
            FROM requested_recordings requested
            CROSS JOIN track_sources source ON source.recording_id=requested.recording_id
            GROUP BY source.recording_id
        )'''
        return self._with_artist_credits(self._tracks_detail(
            f"""JOIN playlist_items pt ON pt.track_source_id=t.id
                LEFT JOIN playable ON playable.recording_id=t.recording_id
                WHERE pt.playlist_id=? ORDER BY pt.position""",
            (playlist_id, playlist_id), occurrence="pt.id", availability="COALESCE(playable.available,0)",
            ctes=ctes))

    @snapshot_read
    def playlist_track_detail(self, playlist_id, video_id):
        """Single-row playlist detail plus 1-based position index (avoids scanning the full playlist)."""
        match = self.conn.execute(
            """SELECT pt.id, pt.position, t.recording_id,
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
        available = playable_source_sql('source')
        requested = 'SELECT ? AS recording_id'
        ctes = f'''{_page_track_ctes(requested)},
        playable AS MATERIALIZED (
            SELECT source.recording_id,MAX({available}) available
            FROM requested_recordings requested
            CROSS JOIN track_sources source ON source.recording_id=requested.recording_id
            GROUP BY source.recording_id
        )'''
        rows = self._with_artist_credits(self._tracks_detail(
            """JOIN playlist_items pt ON pt.track_source_id=t.id
               LEFT JOIN playable ON playable.recording_id=t.recording_id
               WHERE pt.id=?""",
            (match['recording_id'], match['id']), occurrence="pt.id",
            availability="COALESCE(playable.available,0)", ctes=ctes))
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

    def _tracks_detail(self, selection, params, *, occurrence='NULL', availability='t.available', ctes=None):
        if ctes is None:
            ctes = f'{RATING_CTE},{_display_play_counts_cte()}'
        rows = self.conn.execute(
            f"WITH {ctes} "
            f"SELECT {occurrence} occurrence_id,t.id tid, t.video_id vid, t.recording_id, t.identity_key ikey, t.title, t.artist, t.orig_title otitle, t.orig_artist oartist, t.album, t.album_browse_id abrowse, "
            f"       t.duration_s dur, {availability} avail, t.thumbnail thumb, t.genre, t.mb_year, "
            "       COALESCE(pc.plays,0) plays, "
            "       COALESCE(rr.status,'INDIFFERENT') rating_status, "
            f"      {LIKED} liked "
            f"FROM catalog_tracks t {RATING_JOIN} LEFT JOIN play_counts pc ON pc.identity_key=t.identity_key " + selection, params).fetchall()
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
