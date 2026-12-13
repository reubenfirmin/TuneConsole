"""YouTube Music SDK adapter. Handle requests, parser errors and transport here."""
import re
from urllib.error import HTTPError

from ytmusicapi.exceptions import YTMusicError, YTMusicServerError

from yt_playlist.integrations.youtube_music_errors import YouTubeMusicError, YouTubeMusicResponseError
from yt_playlist.integrations.youtube_music_search import search_description


def _call(method, *args, **options):
    """Keep SDK exceptions and their message conventions inside this boundary."""
    try:
        return method(*args, **options)
    except YTMusicError as error:
        # The SDK also uses this class for unreadable renderers and gated
        # access. Only its explicit transport status is an HTTP failure.
        status = re.match(r'Server returned HTTP (\d{3}):', str(error))
        if type(error) is YTMusicServerError and status is not None:
            raise HTTPError('https://music.youtube.com/', int(status[1]),
                            'YouTube Music request failed', None, None) from None
        if (type(error) is YTMusicServerError
                and str(error).partition('\n')[0] == 'No content returned by the server.'):
            raise YouTubeMusicResponseError('YouTube Music response has no content') from None
        # Gated access and unknown server failures must remain failures. They
        # are not a completed lookup with no matching recording.
        raise YouTubeMusicError('YouTube Music operation did not complete') from None
    except (KeyError, IndexError, TypeError, ValueError) as error:
        from yt_playlist.integrations.youtube_music_errors import LibrarySnapshotError

        if isinstance(error, (LibrarySnapshotError, YouTubeMusicResponseError)):
            raise
        raise YouTubeMusicResponseError('YouTube Music response could not be read') from None


class YouTubeProvider:
    """Expose provider operations without exposing the SDK or its transport."""

    def __init__(self, provider):
        self._provider = provider

    @classmethod
    def for_bridge(cls, brand_account_id, bridge):
        from yt_playlist.integrations.youtube_music_sdk import bridge_client

        return cls(bridge_client(brand_account_id, bridge))

    def search(self, query, filter=None, **options):
        return [search_description(row) for row in
                (_call(self._provider.search, query, filter=filter, **options) or [])]

    def get_artist(self, browse_id):
        return _call(self._provider.get_artist, browse_id)

    def get_album(self, browse_id):
        return _call(self._provider.get_album, browse_id)

    @property
    def can_read_albums(self):
        return callable(getattr(self._provider, 'get_album', None))

    def get_home(self):
        return _call(self._provider.get_home)

    def get_song(self, video_id, **options):
        return _call(self._provider.get_song, video_id, **options)

    def get_song_credits(self, video_id):
        """The credits browse key refers to this exact YouTube video."""
        return _call(self._provider.get_song_credits, 'MPTC' + video_id)

    def get_watch_playlist(self, video_id, **options):
        return _call(self._provider.get_watch_playlist, videoId=video_id, **options)

    def get_video_storyboard(self, video_id):
        return _call(self._provider.get_video_storyboard, video_id)

    def get_account_info(self):
        return _call(self._provider.get_account_info)

    def get_history(self):
        return _call(self._provider.get_history)

    @property
    def history_timezone(self):
        return self._provider.history_timezone

    def get_library_songs(self, limit=25, **options):
        return _call(self._provider.get_library_songs, limit=limit, **options)

    def get_library_playlists(self, limit=25):
        return _call(self._provider.get_library_playlists, limit=limit)

    def get_library_albums(self, limit=25, order=None):
        return _call(self._provider.get_library_albums, limit=limit, order=order)

    def get_library_upload_album(self, browse_id):
        return _call(self._provider.get_library_upload_album, browse_id)

    def get_playlist(self, playlist_id, limit=100, **options):
        from yt_playlist.integrations.youtube_music_library import _check_response

        detail = _call(self._provider.get_playlist, playlist_id, limit=limit, **options)
        if isinstance(detail, dict) and 'error' in detail:
            _check_response(detail, 'playlist', 1)
        return detail

    def playlist_read_report(self, playlist_id):
        from yt_playlist.integrations.youtube_music_playlists import playlist_read_report
        return _call(playlist_read_report, self._provider, playlist_id)

    def deletion_read_report(self, playlist_id, expected_brand):
        return _call(self._provider.deletion_read_report, playlist_id, expected_brand)

    def create_playlist(self, title, description, **options):
        return _call(self._provider.create_playlist, title, description, **options)

    def edit_playlist(self, playlist_id, **changes):
        return _call(self._provider.edit_playlist, playlist_id, **changes)

    def delete_playlist(self, playlist_id):
        return _call(self._provider.delete_playlist, playlist_id)

    def add_playlist_items(self, playlist_id, video_ids, **options):
        return _call(self._provider.add_playlist_items, playlist_id, video_ids, **options)

    def ensure_playlist_items(self, playlist_id, items, *, exact=False):
        self._provider.ensure_playlist_items(playlist_id, items, exact=exact)

    def remove_playlist_items(self, playlist_id, tracks):
        return _call(self._provider.remove_playlist_items, playlist_id, tracks)

    def rate_song(self, video_id, rating):
        return _call(self._provider.rate_song, video_id, rating)

    def rate_playlist(self, playlist_id, rating):
        return _call(self._provider.rate_playlist, playlist_id, rating)

    def subscribe_artist(self, channel_id):
        return _call(self._provider.subscribe_artist, channel_id)

    def edit_song_library_status(self, feedback_tokens):
        return _call(self._provider.edit_song_library_status, feedback_tokens)
