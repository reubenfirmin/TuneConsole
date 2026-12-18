"""Catalog/content projections for recommendation consumers.

Listening evidence and training baskets belong to RecEvidenceRepo, exclusions to
RecEligibilityRepo, and ranked library candidates to RecCandidatesRepo. This owner
only projects recorded library metadata; it does not forward those other APIs.
"""
from yt_playlist.repos import listening_views, recording_library
from yt_playlist.repos.catalog_query import (
    LIBRARY_RECORDINGS_SQL, LIBRARY_TRACKS_SQL, is_playable_sql, library_tracks_sql, playable_tracks_sql,
)
from yt_playlist.repos.rating_queries import LIKED, RATING_CTE, RATING_JOIN
from yt_playlist.repos.base import Repo, synchronized, snapshot_read, lookup_read
from yt_playlist.util.years import decade as _decade
from yt_playlist.core.sql import chunked, in_placeholders


class RecQueryRepo(Repo):
    # --- library primitives ---
    @synchronized
    def key_for_video(self, video_id):
        """identity_key for a video_id (track rows carry video_id; the model is keyed by identity_key)."""
        r = self.conn.execute(
            "SELECT identity_key FROM catalog_tracks WHERE video_id=? LIMIT 1", (video_id,)).fetchone()
        return r["identity_key"] if r else None

    @lookup_read
    def track_genres(self, keys) -> dict:
        """{identity_key: genre} for the given keys that have a genre (for labelling clusters)."""
        keys = list(keys)
        if not keys:
            return {}
        qs = in_placeholders(keys)
        return {r["identity_key"]: r["genre"] for r in self.conn.execute(
            f"SELECT identity_key, genre FROM catalog_tracks WHERE identity_key IN ({qs}) AND genre<>''", keys)}

    @synchronized
    def genres_for(self, keys) -> dict:
        if not keys:
            return {}
        q = in_placeholders(keys)
        rows = self.conn.execute(
            f"SELECT identity_key, MIN(genre) genre FROM ({LIBRARY_TRACKS_SQL}) "
            f"WHERE identity_key IN ({q}) AND genre IS NOT NULL AND genre<>'' "
            f"GROUP BY identity_key", list(keys)).fetchall()
        return {r["identity_key"]: r["genre"] for r in rows}

    @synchronized
    def years_for(self, keys) -> dict:
        """{identity_key: release_year_int} for tracks with a usable 4-digit mb_year (#63 temporal card)."""
        if not keys:
            return {}
        q = in_placeholders(keys)
        library = recording_library.TRACKS_SQL
        rows = self.conn.execute(
            f"SELECT identity_key, MIN(mb_year) y FROM ({library}) "
            f"WHERE identity_key IN ({q}) AND mb_year GLOB '[0-9][0-9][0-9][0-9]*' "
            f"GROUP BY identity_key", list(keys)).fetchall()
        return {r["identity_key"]: int(r["y"][:4]) for r in rows}

    @lookup_read
    def track_decades(self, keys) -> dict:
        """{identity_key: '1990'} for keys whose mb_year is a 4-digit year (floored to its decade)."""
        keys = list(keys)
        if not keys:
            return {}
        qs = in_placeholders(keys)
        out = {}
        for r in self.conn.execute(
            f"SELECT identity_key k, MIN(mb_year) y FROM catalog_tracks "
            f"WHERE identity_key IN ({qs}) AND mb_year<>'' GROUP BY identity_key", keys):
            d = _decade(r["y"], as_str=True)
            if d is not None:
                out[r["k"]] = d
        return out

    @lookup_read
    def track_genres_and_decades(self, keys):
        """Read the catalog facts used for ordering and describing a completed selection."""
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}, {}
        marks = in_placeholders(keys)
        genres, years = {}, {}
        for key, genre, year in self.conn.execute(
                f'SELECT identity_key,genre,mb_year FROM catalog_tracks WHERE identity_key IN ({marks})', keys):
            if genre:
                genres[key] = genre
            if year and (key not in years or year < years[key]):
                years[key] = year
        return genres, {key: decade for key, year in years.items()
                        if (decade := _decade(year, as_str=True)) is not None}

    @synchronized
    def track_last_played(self, keys) -> dict:
        """{identity_key: newest play timestamp} for the given keys with any play history.
        Keys never played are absent (caller treats absence as 'coldest')."""
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        inputs, names = listening_views.materialized(keys)
        return dict(self.conn.execute(
            f"WITH {inputs} SELECT identity_key,MAX(at) FROM {names['listening_activity']} "
            'GROUP BY identity_key', keys))

    @synchronized
    def track_artists(self, keys) -> dict:
        """{identity_key: artist} for the given keys that have an artist."""
        keys = list(keys)
        if not keys:
            return {}
        qs = in_placeholders(keys)
        return {r["identity_key"]: r["artist"] for r in self.conn.execute(
            f"SELECT identity_key, MIN(artist) artist FROM catalog_tracks "
            f"WHERE identity_key IN ({qs}) AND artist<>'' GROUP BY identity_key", keys)}

    @synchronized
    def track_popularity(self, keys) -> dict:
        """{identity_key: popularity} (Deezer rank) for keys carrying a popularity value; absent = unknown.
        Powers the 'pop:' mainstream axis (#43). MAX over duplicate video rows picks the most-popular variant."""
        keys = list(keys)
        if not keys:
            return {}
        qs = in_placeholders(keys)
        return {r["identity_key"]: r["p"] for r in self.conn.execute(
            f"SELECT identity_key, MAX(popularity) p FROM ({LIBRARY_TRACKS_SQL}) "
            f"WHERE identity_key IN ({qs}) AND popularity IS NOT NULL GROUP BY identity_key", keys)}

    @synchronized
    def year_play_weights(self, *, owned_weight):
        """Supplied weighting over distinct song/year pairs, aggregated in SQLite."""
        library = recording_library.TRACKS_SQL
        rows = self.conn.execute(
            "WITH tp AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key, plays c "
            "FROM listening_day_counts), "
            f"     songs AS (SELECT DISTINCT identity_key, mb_year FROM ({library}) WHERE mb_year<>'') "
            "SELECT s.mb_year y, SUM(? + COALESCE(tp.c, 0)) w FROM songs s "
            "LEFT JOIN tp ON tp.identity_key = s.identity_key GROUP BY s.mb_year", (owned_weight,)).fetchall()
        return [dict(row) for row in rows]

    @snapshot_read
    def tracks_total(self) -> int:
        """Total tracks in the library (taste-model coverage denominator)."""
        return self.conn.execute(f"SELECT COUNT(*) c FROM ({LIBRARY_RECORDINGS_SQL})").fetchone()["c"]

    @synchronized
    def owned_albums(self) -> set:
        """Canonical release IDs represented in the library or saved."""
        rows = self.conn.execute(
            f"SELECT at.album_id a FROM {self.album_tracks_table} at JOIN ({LIBRARY_TRACKS_SQL}) t ON t.id=at.entry_id "
            "UNION SELECT album_id FROM saved_album_memberships").fetchall()
        return {r["a"] for r in rows if r["a"]}

    @synchronized
    def listener_subjects(self):
        """One row per Library identity. Do not guess a release across conflicting editions."""
        return {key: (artist, release) for key, artist, release in self.conn.execute(f"""
            SELECT r.identity_key, min(nullif(t.artist,'')),
                   CASE WHEN count(DISTINCT nullif(t.album_browse_id,''))=1 THEN max(t.album_browse_id) END
            FROM ({recording_library.RECORDINGS_SQL}) r
            LEFT JOIN catalog_tracks t ON t.recording_id=r.recording_id
            GROUP BY r.recording_id ORDER BY r.identity_key
        """)}

    @synchronized
    def library_keys(self) -> set:
        """All track identity_keys in the library, to filter 'fresh' (unowned) discovery."""
        return {r["identity_key"] for r in self.conn.execute(
            recording_library.RECORDINGS_SQL)}

    @snapshot_read
    def library_artist_ids(self) -> list:
        return [r[0] for r in self.conn.execute(
            f'SELECT DISTINCT ta.artist_id FROM {self.entry_artists_table} ta JOIN ({LIBRARY_TRACKS_SQL}) t ON t.id=ta.entry_id')]

    @snapshot_read
    def tracks_by_artists(self, artist_ids) -> list:
        """Playable owned recordings credited to requested artists, on a private reader.

        Constrain source rows through the credit index before choosing a playable
        representative for each recording.
        """
        if not artist_ids:
            return []
        wanted = sorted(set(artist_ids))
        slots = in_placeholders(wanted)
        # Scope through the credit index once. The same candidate query admits
        # registered files and YouTube sources; neither gets an extra candidate pass.
        rows = self.conn.execute(f'''
            WITH credited AS MATERIALIZED (
                SELECT DISTINCT ta.entry_id FROM {self.entry_artists_table} ta
                WHERE ta.artist_id IN ({slots})
            ), eligible AS (
                SELECT t.*,s.local_id,s.playback_preferred,
                    ROW_NUMBER() OVER (PARTITION BY t.recording_id
                        ORDER BY s.playback_preferred DESC,t.id) choice
                FROM credited c JOIN track_sources s ON s.id=c.entry_id
                JOIN catalog_tracks t ON t.id=s.id
                JOIN ({recording_library.RECORDINGS_SQL}) library ON library.recording_id=t.recording_id
                WHERE t.title<>'' AND (({is_playable_sql('t')}) OR ({recording_library.local_playable_sql('s')}))
            )
            SELECT * FROM eligible WHERE choice=1 ORDER BY identity_key
        ''', wanted)
        return [{"key": r['identity_key'], "recording_id": r['recording_id'],
                 "title": r['title'], "artist": r['artist'],
                 "album": r['album'] or '', "video_id": r['video_id'], "thumbnail": r['thumbnail'],
                 "genre": r['genre'] or '', **({'local_id': r['local_id']} if r['local_id'] else {})}
                for r in rows]

    @synchronized
    def track_content(self) -> dict:
        """{identity_key: (genre, year4)} for tracks with either categorical input."""
        rows = self.conn.execute(
            f"SELECT identity_key k, MIN(genre) g, MIN(mb_year) y FROM ({LIBRARY_TRACKS_SQL}) "
            "WHERE genre<>'' OR mb_year<>'' GROUP BY identity_key").fetchall()
        out = {}
        for r in rows:
            y = r["y"][:4] if (r["y"] and r["y"][:4].isdigit()) else None
            out[r["k"]] = (r["g"], y)
        return out

    # Audio features that feed the content model's "sounds-like" block.
    AUDIO_COLS = ("bpm", "danceability", "mood_happy", "mood_sad", "mood_relaxed",
                  "mood_acoustic", "instrumental", "loudness", "dynamic_complexity",
                  "music_key", "music_scale")

    @synchronized
    def content_inputs_by_keys(self, keys) -> dict:
        """Content-model inputs for changed recordings, without reading the vector corpus."""
        keys = list(dict.fromkeys(keys))
        if not keys:
            return {}
        qs = in_placeholders(keys)
        audio = ", ".join(f"MIN({c}) AS {c}" for c in self.AUDIO_COLS)
        return {r["identity_key"]: {
            "genre": r["genre"], "year": r["year"],
            "audio": {c: r[c] for c in self.AUDIO_COLS if r[c] not in (None, "")},
        } for r in self.conn.execute(
            f"SELECT identity_key, MIN(NULLIF(genre,'')) AS genre, MIN(NULLIF(mb_year,'')) AS year, "
            f"{audio} FROM ({LIBRARY_TRACKS_SQL}) WHERE identity_key IN ({qs}) GROUP BY identity_key", keys)}

    @synchronized
    def artist_genre_counts(self):
        """Distinct recording counts per credited artist and recorded genre."""
        rows = self.conn.execute(
            "SELECT a.id artist_id,a.name artist,t.genre, COUNT(DISTINCT t.identity_key) c "
            f"FROM ({LIBRARY_TRACKS_SQL}) t JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id JOIN artists a ON a.id=ta.artist_id "
            "WHERE t.genre<>'' GROUP BY a.id,t.genre").fetchall()
        return [dict(row) for row in rows]

    @synchronized
    def track_audio_features(self) -> dict:
        """{identity_key: {feature: value}} for tracks carrying any audio metadata. Continuous
        AcousticBrainz/Deezer features plus the categorical music_key / music_scale. One row per
        identity_key (MIN over duplicate video rows); absent features are simply omitted from the
        per-key dict, so the content builder can z-score over only what's present."""
        cols = self.AUDIO_COLS
        sel = ", ".join(f"MIN({c}) {c}" for c in cols)
        where = " OR ".join(f"{c} IS NOT NULL" for c in cols)
        rows = self.conn.execute(
            f"SELECT identity_key k, {sel} FROM ({LIBRARY_TRACKS_SQL}) WHERE {where} GROUP BY identity_key").fetchall()
        out = {}
        for r in rows:
            d = {c: r[c] for c in cols if r[c] is not None and r[c] != ""}
            if d:
                out[r["k"]] = d
        return out

    @lookup_read
    def audio_feature_keys(self, keys) -> set[str]:
        """Subset of `keys` that carry at least one non-empty audio feature."""
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return set()
        cols = self.AUDIO_COLS
        where = " OR ".join(f"({c} IS NOT NULL AND {c} <> '')" for c in cols)
        out = set()
        for page in chunked(keys, 500):
            marks = in_placeholders(page)
            rows = self.conn.execute(
                f"SELECT DISTINCT identity_key FROM ({LIBRARY_TRACKS_SQL}) "
                f"WHERE identity_key IN ({marks}) AND ({where})",
                page,
            ).fetchall()
            out.update(r[0] for r in rows)
        return out

    @lookup_read
    def tracks_by_keys(self, keys, *, include_local=False) -> dict:
        """Display metadata for a set of identity_keys: {key: {title, artist, album, video_id, thumbnail}}."""
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        if include_local:
            return self.group_candidates(keys)
        placeholders = in_placeholders(keys)
        library = recording_library.TRACKS_SQL
        eligible = f'SELECT * FROM ({library}) WHERE identity_key IN ({placeholders})'
        rows = self.conn.execute(
            'SELECT t.identity_key,t.title,t.artist,t.album,t.video_id,t.thumbnail '
            f'FROM ({playable_tracks_sql(eligible)}) t', keys)
        return {row['identity_key']: {'title': row['title'], 'artist': row['artist'],
                'album': row['album'] or '', 'video_id': row['video_id'], 'thumbnail': row['thumbnail']}
                for row in rows}

    @lookup_read
    def playback_sources_by_key(self, keys=None, *, source='all', maximum_duration=None):
        """Available sources of the selected recordings, with no storage preference."""
        if keys is not None:
            keys = tuple(dict.fromkeys(keys))
            if not keys:
                return {}
        parameters, where = [], []
        if keys is not None:
            where.append('identity_key IN (' + in_placeholders(keys) + ')')
            parameters.extend(keys)
        if maximum_duration is not None:
            where.append('(duration_s IS NULL OR duration_s<=?)')
            parameters.append(maximum_duration)
        restrictions = 'WHERE ' + ' AND '.join(where) if where else ''
        rows = self.conn.execute(f'''
            WITH {RATING_CTE}
            SELECT t.*, {LIKED} AS liked
            FROM ({recording_library.library_playback_sources_sql(source)}) t {RATING_JOIN} {restrictions}
            ORDER BY t.playback_preferred DESC,t.id
        ''', parameters)
        results = {}
        for row in rows:
            results.setdefault(row['identity_key'], []).append(dict(row))
        return results

    @synchronized
    def group_candidates(self, keys):
        """Current owned display and eligibility fields for prepared group pools.

        Resolve the playable entry before reading its catalog projection, once
        per recording, rather than reloading metadata in separate pool passes.
        """
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        placeholders = in_placeholders(keys)
        library = recording_library.library_playback_sources_sql()
        rows = self.conn.execute(
            'SELECT t.identity_key,t.title,t.artist,t.album,t.video_id,t.local_id,t.thumbnail,t.genre,t.duration_s,'
            't.recording_id,t.orig_title,t.artist_browse_id FROM ('
            'SELECT s.*,ROW_NUMBER() OVER (PARTITION BY s.recording_id '
            'ORDER BY s.playback_preferred DESC,s.id) AS choice '
            f'FROM ({library}) s WHERE s.identity_key IN ({placeholders})'
            ') t WHERE t.choice=1', keys)
        return {row['identity_key']: dict(row) for row in rows}

    @synchronized
    def library_genre_counts(self):
        """Distinct recording counts per nonempty recorded genre."""
        rows = self.conn.execute(
            f"SELECT genre, COUNT(DISTINCT identity_key) n FROM ({LIBRARY_TRACKS_SQL}) "
            "WHERE genre IS NOT NULL AND genre<>'' GROUP BY genre").fetchall()
        return [dict(row) for row in rows]

    @synchronized
    def keys_for_genres(self, genres):
        """Query only the genre labels selected by the caller."""
        genres = list(dict.fromkeys(genres))
        out = set()
        for page in chunked(genres):
            qs = in_placeholders(page)
            out.update(row[0] for row in self.conn.execute(
                f'SELECT DISTINCT identity_key FROM ({LIBRARY_TRACKS_SQL}) WHERE genre IN ({qs})', page))
        return out

    @snapshot_read
    def top_played_keys(self, limit=10) -> list[str]:
        """Account keys of your most-played songs (for seeding taste-neighbourhood recs)."""
        rows = self.conn.execute(
            "SELECT identity_key k, plays c FROM listening_day_counts "
            "ORDER BY c DESC LIMIT ?", (limit,)).fetchall()
        return [r["k"] for r in rows]

    @snapshot_read
    def play_counts(self) -> dict:
        """{identity_key: account listening-day count}. A key absent from the map has
        never been played (count 0), the primary signal for the Catalog card (your under-played
        catalog)."""
        return {r["identity_key"]: r["c"] for r in self.conn.execute(
            "SELECT identity_key, plays c FROM listening_day_counts").fetchall()}

    @snapshot_read
    def tagged_facets(self):
        return [dict(row) for row in self.conn.execute(
            f"SELECT DISTINCT identity_key,genre,mb_year FROM ({LIBRARY_TRACKS_SQL}) WHERE genre<>'' OR mb_year<>''")]

    @snapshot_read
    def facet_values(self):
        library = recording_library.TRACKS_SQL
        return [dict(row) for row in self.conn.execute(
            f"SELECT DISTINCT genre,mb_year FROM ({library}) WHERE genre<>'' OR mb_year<>''")]

    @snapshot_read
    def library_songs(self, *, maximum_duration) -> list[dict]:
        """Every playable song you own, once per identity_key: {key, video_id, title, artist, album,
        thumbnail, duration, genre, year, liked}.

        The whole collection in one query (~30ms for 4k songs), so a feature that wants to choose
        from everything you have doesn't need to sample it first and then discover the sample was
        missing what you asked for.

        DJ mixes and live sets use the shared rec_eligibility track length limit:
        a 2.5-hour festival set is not a track, and one of them would swallow a
        whole playlist's duration budget by itself."""
        eligible = f'SELECT * FROM ({LIBRARY_TRACKS_SQL}) WHERE duration_s IS NULL OR duration_s<=?'
        rows = self.conn.execute(
            f"WITH {RATING_CTE} SELECT t.identity_key k,t.recording_id,t.video_id vid,s.local_id,t.title,t.artist, "
            "       t.album,t.thumbnail thumb,t.duration_s dur,t.genre,t.mb_year yr, "
            f"      {LIKED} liked "
            f"FROM ({playable_tracks_sql(eligible)}) t "
            f"JOIN track_sources s ON s.id=t.id {RATING_JOIN}", (maximum_duration,)).fetchall()
        out = []
        for r in rows:
            year = str(r["yr"] or "")[:4]
            out.append({"key": r["k"], "recording_id": r['recording_id'], "local_id": r['local_id'],
                        "video_id": r["vid"], "title": r["title"] or "",
                        "artist": r["artist"] or "", "album": r["album"] or "",
                        "thumbnail": r["thumb"], "duration": r["dur"],
                        "genre": r["genre"] or "", "year": int(year) if year.isdigit() else None,
                        "liked": bool(r["liked"])})
        return out

    @lookup_read
    def artist_metadata_for(self, artist_ids, *, per_artist):
        """Recorded metadata from a bounded sample of each exact artist credit."""
        result = {}
        for aid in set(artist_ids):
            rows = self.conn.execute(
                f'SELECT t.genre,t.mb_year FROM (SELECT entry_id FROM {self.entry_artists_table} '
                'WHERE artist_id=? ORDER BY entry_id LIMIT ?) a '
                'JOIN catalog_tracks t ON t.id=a.entry_id', (aid, per_artist)).fetchall()
            result[aid] = [dict(row) for row in rows]
        return result

    @synchronized
    def artist_metadata(self):
        return [dict(row) for row in self.conn.execute(
            f"SELECT DISTINCT recording_id,artist,genre,mb_year FROM ({LIBRARY_TRACKS_SQL}) "
            "WHERE artist<>'' AND (genre<>'' OR mb_year<>'')")]

    # --- genre distributions ---
    @synchronized
    def genre_distribution(self) -> dict:
        """{genre: track_count} over tagged tracks."""
        return {r["genre"]: r["c"] for r in self.conn.execute(
            f"SELECT genre,COUNT(DISTINCT recording_id) c FROM ({LIBRARY_TRACKS_SQL}) WHERE genre<>'' GROUP BY genre")}

    @synchronized
    def genre_play_distribution(self, *, owned_weight) -> dict:
        """Supplied weighting over distinct song/genre pairs, aggregated in SQLite."""
        # Collapse to one row per (song, genre) FIRST: a song commonly has several `tracks` rows
        # (same identity_key, different video_id sources). Without the DISTINCT, the LEFT JOIN below
        # would add (1 + plays) once per source, multiplying a song's weight by its duplicate count.
        library = recording_library.TRACKS_SQL
        rows = self.conn.execute(
            "WITH tp AS MATERIALIZED (SELECT CAST(identity_key AS TEXT) identity_key, plays c "
            "FROM listening_day_counts), "
            f"     songs AS (SELECT DISTINCT identity_key, genre FROM ({library}) WHERE genre <> '') "
            "SELECT s.genre g, SUM(? + COALESCE(tp.c, 0)) w FROM songs s "
            "LEFT JOIN tp ON tp.identity_key = s.identity_key GROUP BY s.genre", (owned_weight,)).fetchall()
        return {r["g"]: r["w"] for r in rows}

    @synchronized
    def playlist_track_genres(self, playlist_id) -> list[str]:
        """Non-empty genres of a playlist's tracks for taste context summaries."""
        return [r["g"] for r in self.conn.execute(
            "SELECT t.genre g FROM playlist_tracks pt JOIN catalog_tracks t ON t.id=pt.track_id "
            "WHERE pt.playlist_id=? AND t.genre<>''", (playlist_id,))]
