"""Detached library evidence for seed lookup and track relationships.

These reads know about catalogue joins and evidence eligibility. They do not
choose explanation kinds, rank explanations, or construct surface responses.
"""
from collections import defaultdict

from yt_playlist.core.cluster_models import (
    AlbumNeighbor, ConnectionEvidence, MAX_EVIDENCE_PLAYLIST, PlaylistNeighbor, SeedGroup, SeedMatches, SeedSong,
)
from yt_playlist.repos.catalog_query import ENRICHMENT_RECORDINGS_SQL, LIBRARY_TRACKS_SQL, playable_source_sql
from yt_playlist.repos.recording_library import library_playback_sources_sql
from yt_playlist.repos import genre_identity
from yt_playlist.repos import embedding_file_references

from yt_playlist.repos.base import GENERATED_GROUP, Repo, snapshot_read, synchronized
from yt_playlist.repos.playlist_eligibility import QUARANTINED_PLAYLIST_IDS_SQL
from yt_playlist.util.matching import search_squash
from yt_playlist.core.sql import in_placeholders


class ClusterEvidenceRepo(Repo):
    @snapshot_read
    def playable_recordings(self, keys, *, maximum_duration, include_new=False):
        """One catalog identity and display metadata per eligible recording."""
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        rows = self.conn.execute(f'''
            SELECT scope.identity_key,scope.recording_id,scope.in_library,scope.in_discovery,
                   t.title,t.artist,t.genre,MIN(NULLIF(t.album,'')) album,
                   MIN(NULLIF(t.thumbnail,'')) thumbnail
            FROM ({ENRICHMENT_RECORDINGS_SQL}) scope
            JOIN track_sources s ON s.recording_id=scope.recording_id
            JOIN catalog_tracks t ON t.id=s.id
            WHERE scope.identity_key IN ({in_placeholders(keys)}) AND (scope.in_library OR ?)
              AND {playable_source_sql('s')} AND (t.duration_s IS NULL OR t.duration_s<=?)
            GROUP BY scope.recording_id''', (*keys, include_new, maximum_duration))
        return {row['identity_key']: dict(row) for row in rows}

    @synchronized
    def connection(self, key, path_keys, *, max_playlist=MAX_EVIDENCE_PLAYLIST,
                   exclude_quarantined=True, generated_group=GENERATED_GROUP) -> ConnectionEvidence:
        """Relationships to distinct other tracks, without interpreting the facts.

        The caller supplies playlist size and quarantine criteria.
        Listening-day evidence proves a shared account/day only.
        All fields are detached from SQLite before the lock is released.
        """
        path = [k for k in dict.fromkeys(path_keys) if k and k != key]
        if not key or not path:
            return ConnectionEvidence()
        qs = in_placeholders(path)
        child = self.conn.execute(
            "SELECT MIN(artist) artist, MIN(NULLIF(genre,'')) genre, "
            f"MIN(NULLIF(mb_year,'')) yr FROM ({LIBRARY_TRACKS_SQL}) WHERE identity_key=?", (key,)).fetchone()
        same_artist = self.conn.execute(f'''
            SELECT a.name
            FROM recordings r JOIN track_sources s ON s.recording_id=r.id
            JOIN {self.entry_artists_table} c ON c.entry_id=s.id
            JOIN artists a ON a.id=c.artist_id
            WHERE r.identity_key=? AND a.id IN (
                SELECT pc.artist_id
                FROM recordings pr JOIN track_sources ps ON ps.recording_id=pr.id
                JOIN {self.entry_artists_table} pc ON pc.entry_id=ps.id
                WHERE pr.identity_key IN ({qs})
            )
            ORDER BY a.id LIMIT 1
        ''', [key, *path]).fetchone()
        quarantine = f'AND cp.pid NOT IN ({QUARANTINED_PLAYLIST_IDS_SQL})' if exclude_quarantined else ''
        playlists = self.conn.execute(
            "SELECT cp.pid pid,t.artist artist FROM "
            "(SELECT DISTINCT pt.playlist_id pid FROM playlist_tracks pt "
            " JOIN catalog_tracks t ON t.id=pt.track_id WHERE t.identity_key=?) cp "
            "JOIN playlist_tracks pt ON pt.playlist_id=cp.pid JOIN catalog_tracks t ON t.id=pt.track_id "
            f"WHERE t.identity_key IN ({qs}) "
            "AND cp.pid NOT IN (SELECT playlist_id FROM playlist_tracks "
            "                   GROUP BY playlist_id HAVING COUNT(*)>?) "
            + quarantine,
            [key, *path, max_playlist, *([generated_group] if exclude_quarantined else [])]).fetchall()
        album = self.conn.execute(
            f"SELECT a.title al,t2.artist ar FROM catalog_tracks t1 JOIN {self.album_tracks_table} a1 ON a1.entry_id=t1.id "
            f"JOIN {self.album_tracks_table} a2 ON a2.album_id=a1.album_id JOIN albums a ON a.id=a1.album_id "
            "JOIN catalog_tracks t2 ON t2.id=a2.entry_id "
            f"WHERE t1.identity_key=? AND NULLIF(a.title,'') IS NOT NULL AND t2.identity_key IN ({qs}) "
            "AND t2.identity_key<>? LIMIT 1", [key, *path, key]).fetchone()
        same_day = self.conn.execute(
            "SELECT 1 FROM listening_days h1 JOIN listening_days h2 "
            "ON h2.account_id=h1.account_id AND h2.day=h1.day "
            f"WHERE h1.identity_key=? AND h2.identity_key IN ({qs}) LIMIT 1", [key, *path]).fetchone()
        genres = self.conn.execute(
            f"SELECT DISTINCT genre FROM ({LIBRARY_TRACKS_SQL}) WHERE identity_key IN ({qs}) AND genre<>''", path).fetchall()
        years = self.conn.execute(
            f"SELECT DISTINCT mb_year FROM ({LIBRARY_TRACKS_SQL}) WHERE identity_key IN ({qs}) AND mb_year<>''", path).fetchall()
        return ConnectionEvidence(
            artist=(child['artist'] or '').strip(), genre=child['genre'] or '', year=child['yr'] or '',
            same_artist=same_artist['name'] if same_artist else None,
            playlists=tuple(PlaylistNeighbor(r['pid'], r['artist'] or '') for r in playlists),
            album=AlbumNeighbor(album['al'], album['ar']) if album else None,
            same_day=same_day is not None,
            path_genres=tuple(r['genre'] for r in genres), path_years=tuple(r['mb_year'] for r in years),
            family=genre_identity.family(self.conn, child['genre']),
            path_families=tuple(genre_identity.family(self.conn, r['genre']) for r in genres))

    @snapshot_read
    def seed_matches(self, query, *, limit=8, generated_group=GENERATED_GROUP) -> SeedMatches:
        """Vector-backed groups and songs, with database relevance order intact.

        Normalization is shared with searchnorm(): punctuation, whitespace, and
        accents do not affect matches. The limit applies independently per kind.
        """
        qn = search_squash(query or '')
        if not qn:
            return SeedMatches()
        like = '%' + qn + '%'
        vectors = embedding_file_references.relation('recording')
        candidates = (
            f"SELECT t.identity_key,t.title,t.artist FROM ({LIBRARY_TRACKS_SQL}) t JOIN {vectors} rv "
            "ON rv.recording_id=t.recording_id AND rv.space='collaborative' "
            f"UNION SELECT identity_key,source_title,source_artist FROM ({library_playback_sources_sql('local')})")
        rows = self.conn.execute(
            "SELECT t.identity_key,t.title,t.artist,"
            "searchnorm(t.artist) LIKE ? AS artist_hit,"
            "searchnorm(t.title) LIKE ? AS song_hit "
            f"FROM ({candidates}) t "
            "WHERE searchnorm(t.artist) LIKE ? OR searchnorm(t.title) LIKE ?",
            (like, like, like, like),
        ).fetchall()
        artist_keys = defaultdict(set)
        song_meta = {}
        for r in rows:
            key, title, artist = r['identity_key'], r['title'], r['artist']
            if r['artist_hit'] and artist:
                artist_keys[artist].add(key)
            if r['song_hit']:
                prev = song_meta.get(key)
                if prev is None:
                    song_meta[key] = [title or '', artist or '']
                else:
                    if (title or '') < prev[0]:
                        prev[0] = title or ''
                    if (artist or '') < prev[1]:
                        prev[1] = artist or ''
        artists = tuple(
            SeedGroup(label, len(keys), tuple(sorted(keys)))
            for label, keys in sorted(artist_keys.items(), key=lambda item: -len(item[1]))[:limit]
        )
        songs_ranked = sorted(
            ((title, artist, key) for key, (title, artist) in song_meta.items()),
            key=lambda item: (
                0 if search_squash(item[0]) == qn else (1 if search_squash(item[0]).startswith(qn) else 2),
                len(item[0]),
                item[0],
            ),
        )[:limit]
        playlists = self.conn.execute(
            "SELECT p.title label,COUNT(DISTINCT t.identity_key) n,"
            "GROUP_CONCAT(DISTINCT t.identity_key) keys "
            "FROM active_playlists p JOIN playlist_tracks pt ON pt.playlist_id=p.id "
            f"JOIN catalog_tracks t ON t.id=pt.track_id JOIN {vectors} rv ON rv.recording_id=t.recording_id AND rv.space='collaborative' "
            f"WHERE searchnorm(p.title) LIKE ? AND p.id NOT IN ({QUARANTINED_PLAYLIST_IDS_SQL}) "
            "GROUP BY p.id ORDER BY n DESC LIMIT ?", (like, generated_group, limit)).fetchall()
        return SeedMatches(
            artists=artists,
            playlists=tuple(SeedGroup(r['label'], r['n'], tuple(r['keys'].split(','))) for r in playlists),
            songs=tuple(SeedSong(title, artist, key) for title, artist, key in songs_ranked))
