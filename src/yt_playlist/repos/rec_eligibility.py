"""Shared library eligibility, generated-playlist quarantine and feedback exclusions.

All reads use this repository's connection, including when called on a pinned reader.
Candidate ranking and historical basket construction consume these rules explicitly.
"""
from yt_playlist.repos.base import GENERATED_GROUP, Repo, synchronized, lookup_read
from yt_playlist.repos.playlist_eligibility import QUARANTINED_PLAYLIST_IDS_SQL
from yt_playlist.repos.catalog_query import playable_tracks_sql
from yt_playlist.repos.sql import in_placeholders


def exclude_ids(column, ids, *, connective="AND") -> str:
    """SQL exclusion for internal integer playlist IDs, never untrusted input."""
    if not ids:
        return ""
    return f" {connective} {column} NOT IN ({','.join(str(int(i)) for i in ids)})"


def duration_clause(column, maximum_seconds):
    """Render an internal column predicate for an explicit duration bound."""
    return f'({column} IS NULL OR {column} <= {float(maximum_seconds)})'


class RecEligibilityRepo(Repo):
    @lookup_read
    def offered_recordings(self, keys):
        """Recheck a recording offer using any currently playable exact source."""
        keys = tuple(dict.fromkeys(key for key in keys if key))
        if not keys:
            return {}
        marks = in_placeholders(keys)
        sources = playable_tracks_sql(f'SELECT * FROM catalog_tracks WHERE identity_key IN ({marks})',
                                      prefer_playback=True)
        return {row['key']: dict(row) for row in self.conn.execute(f'''
            SELECT t.identity_key AS key,t.recording_id,t.video_id,t.title,t.artist,t.album,t.thumbnail,
                   CASE WHEN s.source_type='local' THEN s.available ELSE t.available END AS available,
                   t.duration_s AS duration,t.genre,t.mb_year AS year
            FROM ({sources}) t JOIN track_sources s ON s.id=t.id
        ''', keys)}

    @lookup_read
    def offered_tracks(self, videos) -> dict:
        """Current identity and playability of the exact YouTube sources in a saved offer."""
        videos = list(dict.fromkeys(video for video in videos if video))
        if not videos:
            return {}
        qs = in_placeholders(videos)
        return {row['video_id']: dict(row) for row in self.conn.execute(
            'SELECT identity_key AS key,recording_id,video_id,title,artist,album,thumbnail,available,'
            f'duration_s AS duration,genre,mb_year AS year FROM catalog_tracks WHERE video_id IN ({qs})', videos)}

    @lookup_read
    def offer_metadata(self, videos) -> dict:
        """Current genre and edit evidence for bounded offered YouTube sources."""
        videos = list(dict.fromkeys(videos))
        if not videos:
            return {}
        qs = in_placeholders(videos)
        return {row['video_id']: dict(row) for row in self.conn.execute(
            'SELECT video_id,genre,duration_s AS duration,orig_title,artist_browse_id '
            f'FROM catalog_tracks WHERE video_id IN ({qs})', videos)}

    @lookup_read
    def suppressed_candidate_keys(self, keys, now, *, surface, scope, track_kinds,
                                  global_kind, artist_kind) -> set:
        """Loaded candidate identities matching explicit feedback criteria."""
        keys = list(dict.fromkeys(keys))
        if not keys:
            return set()
        qs = in_placeholders(keys)
        kinds = in_placeholders(track_kinds)
        blocked = {r[0] for r in self.conn.execute(
            f"SELECT item_key FROM rec_feedback WHERE item_key IN ({qs}) "
            f'AND ((surface=? AND scope=? AND kind IN ({kinds})) '
            'OR kind=?) AND (until IS NULL OR until>?)',
            [*keys, surface, scope, *track_kinds, global_kind, now])}
        blocked.update(r[0] for r in self.conn.execute(
            "SELECT DISTINCT r.identity_key FROM rec_feedback f "
            f"JOIN {self.entry_artists_table} ta ON ta.artist_id=f.artist_id "
            "JOIN track_sources e ON e.id=ta.entry_id JOIN recordings r ON r.id=e.recording_id "
            f'WHERE r.identity_key IN ({qs}) AND f.kind=? AND (f.until IS NULL OR f.until>?)',
            [*keys, artist_kind, now]))
        return blocked

    @synchronized
    def excluded_playlist_ids(self, group=GENERATED_GROUP) -> set:
        """Generated playlists stay excluded until adoption, regardless of group."""
        return {r['id'] for r in self.conn.execute(QUARANTINED_PLAYLIST_IDS_SQL, (group,))}

    @synchronized
    def generated_track_keys(self, group=GENERATED_GROUP) -> set:
        """Keys held in unadopted generated playlists, for retention and provenance.

        Membership does not suppress a recommendation or change taste fit.
        """
        return {r["identity_key"] for r in self.conn.execute(
            "SELECT DISTINCT t.identity_key FROM playlist_tracks pt "
            "JOIN catalog_tracks t ON t.id=pt.track_id JOIN active_playlists p ON p.id=pt.playlist_id "
            "JOIN quarantined_playlists g ON g.playlist_scope_id=p.playlist_scope_id WHERE g.name=?", (group,))}

    @synchronized
    def generated_only_keys(self, group=GENERATED_GROUP) -> set:
        """Keys present only in quarantined playlists; plays never lift quarantine."""
        excl = self.excluded_playlist_ids(group)
        if not excl:
            return set()
        qs = in_placeholders(excl)
        rows = self.conn.execute(
            "SELECT t.identity_key k FROM playlist_tracks pt JOIN catalog_tracks t ON t.id=pt.track_id "
            "GROUP BY t.identity_key "
            f"HAVING SUM(CASE WHEN pt.playlist_id IN ({qs}) THEN 0 ELSE 1 END)=0",
            list(excl)).fetchall()
        return {r["k"] for r in rows}

    @synchronized
    def catchall_playlist_ids(self, size_floor) -> set:
        """Playlist IDs with row counts above the supplied bound."""
        return {r["pid"] for r in self.conn.execute(
            "SELECT playlist_id pid, COUNT(*) n FROM playlist_tracks GROUP BY playlist_id HAVING n > ?",
            (size_floor,))}
