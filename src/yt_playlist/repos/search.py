"""Bounded library search facts, without sampling or display construction."""
from yt_playlist.repos import recording_versions
from yt_playlist.repos.base import Repo, synchronized
from yt_playlist.repos.catalog_query import EXPLICIT_TRACKS_SQL, library_tracks_sql, playable_tracks_sql
from yt_playlist.repos.recording_library import library_playback_sources_sql
from yt_playlist.util.music_matching import match_score, words


def _like(query):
    escaped = query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return f'%{escaped}%'


class SearchRepo(Repo):
    @synchronized
    def artist_matches(self, query, *, limit):
        pattern = _like(query)
        return [dict(row) for row in self.conn.execute(
            "WITH matching_artists AS ("
            " SELECT a.id,a.name FROM artists a WHERE a.redirect_artist_id IS NULL "
            " AND (a.name LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM artist_aliases aa "
            " WHERE aa.artist_id=a.id AND aa.alias LIKE ? ESCAPE '\\'))"
            "), library_artists AS ("
            " SELECT ta.artist_id,t.identity_key,t.thumbnail,CASE WHEN COALESCE(t.available,1)<>0 "
            f"THEN NULLIF(t.video_id,'') END video_id,NULL album_browse FROM ({library_tracks_sql()}) t "
            f" JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id "
            " WHERE ta.artist_id IN (SELECT id FROM matching_artists) UNION ALL "
            " SELECT aa.artist_id,NULL,a.thumbnail,NULL,(SELECT p.provider_id FROM album_provider_ids p "
            " WHERE p.album_id=a.id AND p.provider='youtube' AND p.is_primary=1) FROM albums a "
            " JOIN album_artists aa ON aa.album_id=a.id "
            " WHERE aa.artist_id IN (SELECT id FROM matching_artists) "
            " AND EXISTS (SELECT 1 FROM saved_album_memberships m WHERE m.album_id=a.id)"
            ") SELECT ma.id artist_id,ma.name artist,COUNT(DISTINCT l.identity_key) n,MIN(l.thumbnail) thumb,"
            "MIN(l.video_id) video_id,MIN(l.album_browse) album_browse,"
            "(SELECT p.provider_id FROM artist_provider_ids p WHERE p.artist_id=ma.id AND p.provider='youtube' "
            "ORDER BY p.provider_id LIMIT 1) browse_id "
            "FROM matching_artists ma JOIN library_artists l ON l.artist_id=ma.id "
            "GROUP BY ma.id ORDER BY n DESC,ma.name,ma.id LIMIT ?", (pattern, pattern, limit))]

    @synchronized
    def artist_tracks(self, artist_id, *, limit):
        eligible = playable_tracks_sql(
            f'SELECT t.* FROM ({library_tracks_sql()}) t WHERE EXISTS (SELECT 1 FROM {self.entry_artists_table} ta '
            'WHERE ta.entry_id=t.id AND ta.artist_id=?)')
        return [dict(row) for row in self.conn.execute(
            'SELECT title, artist, duration_s, recording_id, identity_key key, video_id vid, thumbnail thumb '
            f'FROM ({eligible}) LIMIT ?', (artist_id, limit))]

    @synchronized
    def search_version_memberships(self, recordings):
        """Resolve Versions only for recordings with matching search descriptions."""
        groups = [row[0] for row in self.conn.execute(f'''
            WITH {recording_versions.target_recordings_cte(len(recordings))}
            SELECT DISTINCT l.version_group_id FROM target_recordings tr
            CROSS JOIN recording_relationships l ON l.recording_id=tr.id
            WHERE {recording_versions.ACCEPTED_GROUP}
        ''', recordings + recordings)]
        return recording_versions.group_memberships(self.conn, only_groups=groups)[0]

    @synchronized
    def artist_albums(self, artist_id, *, limit):
        return [dict(row) for row in self.conn.execute(
            "SELECT a.id,a.title album,COALESCE(p.provider_id,local.provider_id) browse,COALESCE(a.thumbnail,("
            f" SELECT MIN(t.thumbnail) FROM {self.album_tracks_table} at JOIN ({EXPLICIT_TRACKS_SQL}) t ON t.id=at.entry_id "
            " WHERE at.album_id=a.id)) thumb FROM albums a "
            "LEFT JOIN album_provider_ids p ON p.album_id=a.id AND p.provider='youtube' AND p.is_primary=1 "
            "LEFT JOIN album_provider_ids local ON local.album_id=a.id AND local.provider='local' "
            "WHERE a.canonical_album_id IS NULL AND NULLIF(a.title,'') IS NOT NULL "
            "AND NULLIF(COALESCE(p.provider_id,local.provider_id),'') IS NOT NULL AND ("
            f" EXISTS (SELECT 1 FROM {self.album_tracks_table} at JOIN ({EXPLICIT_TRACKS_SQL}) t ON t.id=at.entry_id "
            f" JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id WHERE at.album_id=a.id AND ta.artist_id=?) "
            " OR (EXISTS (SELECT 1 FROM saved_album_memberships m WHERE m.album_id=a.id) "
            " AND EXISTS (SELECT 1 FROM album_artists aa WHERE aa.album_id=a.id AND aa.artist_id=?))) "
            'ORDER BY a.id LIMIT ?', (artist_id, artist_id, limit))]

    @synchronized
    def artist_playlists(self, artist_id, *, excluded_group, limit):
        return [dict(row) for row in self.conn.execute(
            "SELECT p.id pid, p.provider_playlist_id ytm, p.title title, p.thumbnail thumb "
            "FROM active_playlists p JOIN playlist_tracks pt ON pt.playlist_id=p.id "
            "JOIN catalog_tracks t ON t.id=pt.track_id "
            f"JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id "
            "LEFT JOIN quarantined_playlists g ON g.playlist_scope_id=p.playlist_scope_id "
            "WHERE ta.artist_id=? AND (g.name IS NULL OR g.name<>?) "
            'GROUP BY p.id LIMIT ?', (artist_id, excluded_group, limit))]

    @synchronized
    def song_matches(self, query, *, limit, source='all'):
        terms = tuple(dict.fromkeys(words(query)))
        if not terms:
            return []

        def score_row(title, artist, orig_title, orig_artist):
            primary = match_score(query, title, artist)
            if (not orig_title and not orig_artist) or (orig_title == title and orig_artist == artist):
                return primary
            return max(primary, match_score(query, orig_title, orig_artist))

        hay = ("COALESCE(title,'') || ' ' || COALESCE(artist,'') "
               "|| ' ' || COALESCE(orig_title,'') || ' ' || COALESCE(orig_artist,'')")
        needs_python = f"({hay} GLOB '*[^ -~]*' OR INSTR({hay}, '''') > 0)"
        term_clauses = ' AND '.join(f"{hay} LIKE ? ESCAPE '\\'" for _ in terms)
        self.conn.create_function('music_search_score', 4, score_row, deterministic=True)
        return [dict(row) for row in self.conn.execute(
            'WITH named AS MATERIALIZED (SELECT title,artist,'
            'id,recording_id,identity_key,video_id,thumbnail,local_id,album,duration_s,orig_title,orig_artist,library_origin '
            f'FROM ({library_playback_sources_sql()}) WHERE ({needs_python} OR ({term_clauses}))), '
            'matched AS (SELECT *,music_search_score(title,artist,orig_title,orig_artist) AS score FROM named), '
            'ranked AS (SELECT *,row_number() OVER (PARTITION BY recording_id '
            'ORDER BY library_origin IS NULL,id) preferred FROM matched WHERE score>0) '
            'SELECT title,artist,recording_id,identity_key key,video_id vid,thumbnail thumb,local_id,album,duration_s '
            'FROM ranked WHERE preferred=1 ORDER BY score DESC,title,id LIMIT ?',
            (*(_like(term) for term in terms), limit))]

    @synchronized
    def playlist_matches(self, query, *, excluded_group, limit):
        return [dict(row) for row in self.conn.execute(
            "SELECT p.id pid, p.provider_playlist_id ytm, p.title title, p.thumbnail thumb "
            "FROM active_playlists p LEFT JOIN quarantined_playlists g ON g.playlist_scope_id=p.playlist_scope_id "
            "WHERE p.title LIKE ? ESCAPE '\\' AND (g.name IS NULL OR g.name<>?) "
            'GROUP BY p.id LIMIT ?', (_like(query), excluded_group, limit))]
