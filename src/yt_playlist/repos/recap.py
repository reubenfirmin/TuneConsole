"""SQLite facts used to prepare the monthly recap."""
from yt_playlist.repos.catalog_query import LIBRARY_TRACKS_SQL
from yt_playlist.repos.base import Repo, lookup_read, snapshot_read
from yt_playlist.core.sql import chunked, in_placeholders


_TASTE_FILTER = """COALESCE(is_generated,0)=0 AND NOT EXISTS (
    SELECT 1 FROM quarantined_playlists q JOIN playlist_scopes s ON s.id=q.playlist_scope_id
    WHERE q.name=? AND s.provider_playlist_id=pe.playlist_ytm_id
    AND (s.account_id IS NULL OR s.account_id=pe.account_id))"""


class RecapRepo(Repo):
    @snapshot_read
    def plays(self, since, until, *, quarantine_group):
        return [dict(r) for r in self.conn.execute(
            "SELECT pe.id,account_id, identity_key, video_id, played_at, playlist_ytm_id,c.day "
            "FROM play_event_subjects pe JOIN play_event_calendar c ON c.event_id=pe.id "
            f"WHERE c.day>=date(?,'unixepoch') AND c.day<date(?,'unixepoch') AND {_TASTE_FILTER} "
            "ORDER BY played_at, pe.id",
            (since, until, quarantine_group))]

    @snapshot_read
    def play_sources(self, event_ids):
        event_ids = list(dict.fromkeys(event_ids))
        sources = {}
        for page in chunked(event_ids):
            qs = in_placeholders(page)
            for event_id, source in self.conn.execute(
                    f'SELECT event_id,source FROM play_event_sources WHERE event_id IN ({qs})', page):
                sources.setdefault(event_id, []).append(source)
        return sources

    @snapshot_read
    def first_plays(self, until, *, quarantine_group):
        return {r[0]: r[1] for r in self.conn.execute(
            "SELECT identity_key, MIN(CAST(strftime('%s',c.day) AS REAL)) FROM play_event_subjects pe "
            "JOIN play_event_calendar c ON c.event_id=pe.id "
            f"WHERE c.day<date(?,'unixepoch') AND {_TASTE_FILTER} "
            "GROUP BY identity_key", (until, quarantine_group))}

    @snapshot_read
    def first_observations(self, until):
        return {r[0]: r[1] for r in self.conn.execute(
                "SELECT identity_key,MIN(day_ts) FROM listening_days WHERE day_ts<? "
                "GROUP BY identity_key", (until,))}

    @snapshot_read
    def source_spans(self):
        return {(r[0], r[1]): (r[2], r[3]) for r in self.conn.execute(
            "SELECT pe.account_id,s.source,MIN(CAST(strftime('%s',c.day) AS REAL)),"
            "MAX(CAST(strftime('%s',c.day) AS REAL)) FROM play_events pe "
            "JOIN play_event_calendar c ON c.event_id=pe.id "
            "JOIN play_event_sources s ON s.event_id=pe.id GROUP BY pe.account_id,s.source")}

    @snapshot_read
    def track_metadata(self):
        return [dict(row) for row in self.conn.execute(
            f'SELECT identity_key,title,artist,genre,mb_year FROM ({LIBRARY_TRACKS_SQL}) ORDER BY id')]

    @snapshot_read
    def track_albums(self):
        return [tuple(row) for row in self.conn.execute(
                f"SELECT DISTINCT t.identity_key,p.provider_id FROM ({LIBRARY_TRACKS_SQL}) t JOIN {self.album_tracks_table} at ON at.entry_id=t.id "
                "JOIN album_provider_ids p ON p.album_id=at.album_id AND p.provider='youtube' AND p.is_primary=1")]

    @snapshot_read
    def artist_labels(self):
        return dict(self.conn.execute('SELECT id,name FROM artists'))

    @snapshot_read
    def track_artists(self):
        return [tuple(row) for row in self.conn.execute(
            'SELECT r.identity_key,a.artist_id FROM recording_listening_artists a '
            'JOIN recordings r ON r.id=a.recording_id ORDER BY a.artist_id')]

    @snapshot_read
    def familiar_artists(self, *, quarantine_group):
        return {r[0] for r in self.conn.execute(
            "SELECT DISTINCT a.artist_id FROM playlist_tracks pt JOIN track_sources t ON t.id=pt.track_id "
            "JOIN recording_listening_artists a ON a.recording_id=t.recording_id "
            "JOIN active_playlists p ON p.id=pt.playlist_id WHERE p.playlist_scope_id NOT IN "
            "(SELECT playlist_scope_id FROM quarantined_playlists WHERE name=?) UNION SELECT a.artist_id FROM account_albums m "
            "JOIN album_artists a ON a.album_id=m.album_id", (quarantine_group,))}

    @snapshot_read
    def full_album_tracks(self):
        return [dict(row) for row in self.conn.execute(
                "SELECT a.id,a.title,a.artist,a.thumbnail,p.provider_id browse_id, "
                "COALESCE(r.identity_key,o.raw_identity_key) track_key "
                "FROM albums a "
                "JOIN album_tracklists t ON t.id=a.current_tracklist_id AND t.status='complete' "
                "JOIN album_provider_ids p ON p.album_id=a.id AND p.provider='youtube' AND p.is_primary=1 "
                "JOIN album_track_occurrences o ON o.tracklist_id=t.id "
                "LEFT JOIN album_occurrence_sources s ON s.occurrence_id=o.id "
                "  AND NOT EXISTS ("
                "      SELECT 1 FROM album_occurrence_sources s2 "
                "      WHERE s2.occurrence_id=o.id "
                "        AND (s2.entry_id<s.entry_id OR (s2.entry_id=s.entry_id AND s2.provider<s.provider))) "
                "LEFT JOIN track_sources e ON e.id=s.entry_id "
                "LEFT JOIN recordings r ON r.id=COALESCE(e.recording_id,"
                "CASE WHEN s.entry_id IS NOT NULL THEN NULL ELSE o.recording_id END)")]

    @snapshot_read
    def created_playlists(self, since, until, *, quarantine_group, creation_sources):
        qs = in_placeholders(creation_sources)
        return [dict(r) for r in self.conn.execute(
            "WITH candidates AS (SELECT provider_playlist_id,created_at,account_id,"
            "MIN(title) OVER (PARTITION BY provider_playlist_id) title,"
            "MAX(track_count) OVER (PARTITION BY provider_playlist_id) track_count,"
            "ROW_NUMBER() OVER (PARTITION BY provider_playlist_id ORDER BY created_at,id) first_created "
            "FROM active_playlists "
            f"WHERE created_at>=? AND created_at<? AND created_at_source IN ({qs}) "
            "AND playlist_scope_id NOT IN (SELECT playlist_scope_id FROM quarantined_playlists WHERE name=?) "
            "AND playlist_scope_id NOT IN (SELECT id FROM playlist_scopes WHERE recipe_revision IS NOT NULL) "
            ") SELECT provider_playlist_id,title,created_at,track_count,account_id "
            "FROM candidates WHERE first_created=1 ORDER BY created_at,provider_playlist_id",
            (since, until, *creation_sources, quarantine_group))]

    @lookup_read
    def calendars(self):
        return dict(self.conn.execute('SELECT id,listening_timezone FROM accounts WHERE listening_timezone IS NOT NULL'))
