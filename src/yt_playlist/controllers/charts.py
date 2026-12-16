"""Chart presentation and listening policy over detached repository results."""
from yt_playlist.util.matching import recording_title


_PLAYLIST_SESSION_GAP_SECONDS = 1800


class Charts:
    def __init__(self, repository, *, presentation=lambda rows: rows):
        self.repository = repository
        self.presentation = presentation

    def album_labels(self, ids=None):
        return {key: title or 'Album' for key, title in self.repository.album_labels(ids=ids).items()}

    def artist_labels(self, ids=None):
        return self.repository.artist_labels(ids=ids)

    def playlist_labels(self, ids=None):
        return {key: title or 'Playlist' for key, title in self.repository.playlist_labels(ids=ids).items()}

    def get_playlist_playback_stats(self, *, gap_seconds=_PLAYLIST_SESSION_GAP_SECONDS):
        return self.repository.get_playlist_playback_stats(gap_seconds=gap_seconds)

    def playlist_session_starts(self, *, since=None, until=None, gap_seconds=_PLAYLIST_SESSION_GAP_SECONDS):
        return self.repository.playlist_session_starts(
            gap_seconds=gap_seconds, since=since, until=until)

    def recently_played_playlist_scopes(self, since, until, *, scope=None):
        return self.repository.recently_played_playlist_scopes(since, until, scope=scope)

    def story_tracks(self, *, since, artist=None, genres=(), limit=3):
        if limit <= 0 or not (artist or genres):
            return []
        songs, seen = [], set()
        with self.repository.story_track_rows(since=since, artist=artist, genres=genres) as rows:
            for row in rows:
                display = recording_title(row['title']), recording_title(row['artist'])
                if display in seen:
                    continue
                seen.add(display)
                songs.append(row)
                if len(songs) >= limit:
                    break
        return songs

    def ticker_thumbnails(self, dimension, ids=None):
        return self.repository.ticker_thumbnails(dimension, ids=ids)

    def album_browse_ids(self, ids=None):
        return self.repository.album_browse_ids(ids=ids)

    def history_bounds(self):
        return self.repository.history_bounds()

    def corpus_distribution(self, dimension):
        return self.repository.corpus_distribution(dimension)

    def ticker_distributions(self, dimension, periods):
        return self.repository.ticker_distributions(dimension, periods)

    def listen_distribution(self, dimension, since=None, until=None):
        if dimension == 'playlist':
            counts = {}
            for pid, at in self.playlist_session_starts(since=since, until=until):
                if (since is None or at >= since) and (until is None or at < until):
                    key = f'@playlist:{pid}'
                    counts[key] = counts.get(key, 0) + 1
            return counts
        return self.repository.listen_distribution(dimension, since, until)

    def get_playlist_listen_stats(self):
        return self.repository.get_playlist_listen_stats()

    def get_playlist_track_recency(self, *, include_generated=False, playlist_id=None):
        return self.repository.get_playlist_track_recency(
            include_generated=include_generated, playlist_id=playlist_id)

    def top_tracks(self, limit=100, since=None):
        return self.repository.top_tracks(limit, since)

    def top_artists(self, limit=100, since=None):
        return self.repository.top_artists(limit, since)

    def top_artist_shares(self, limit=12):
        return self.repository.top_artist_shares(limit)

    def story_activity(self, since):
        return self.repository.story_activity(since)

    def artist_thumbnail(self, artist):
        return self.repository.artist_thumbnail(artist)

    def genre_representative(self, genres):
        return self.repository.genre_representative(genres)

    def playlist_tracks_detail(self, playlist_id):
        return self.presentation(self.repository.playlist_tracks_detail(playlist_id))

    def playlist_track_cells(self, playlist_id):
        return self.repository.playlist_track_cells(playlist_id)

    def playlist_track_headers(self, playlist_id):
        return self.repository.playlist_track_headers(playlist_id)

    def playlist_track_basic(self, playlist_id, video_id):
        return self.repository.playlist_track_basic(playlist_id, video_id)

    def tv_playlist_tracks(self, playlist_id):
        return self.repository.tv_playlist_tracks(playlist_id)

    def playlist_track_detail(self, playlist_id, video_id):
        result = self.repository.playlist_track_detail(playlist_id, video_id)
        if result is None:
            return None
        idx, track = result
        return idx, self.presentation([track])[0]

    def video_tracks_detail(self, video_ids):
        return self.presentation(self.repository.video_tracks_detail(video_ids))

    def track_play_counts(self, recording_ids, video_ids):
        return self.repository.track_play_counts(recording_ids, video_ids)

    def registered_album_tracks(self, local_ids):
        return self.presentation(self.repository.registered_album_tracks(local_ids))

    def album_tracks_detail(self, album_browse_id):
        return self.presentation(self.repository.album_tracks_detail(album_browse_id))

    def artist_songs(self, artist, browse_id=None):
        return self.presentation(self.repository.artist_songs(artist, browse_id))
