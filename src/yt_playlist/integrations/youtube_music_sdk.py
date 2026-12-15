"""SDK adapter for provider reads that need custom parsing or pagination."""
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicError, YTMusicUserError
from ytmusicapi.navigation import CREDITS_SECTIONS, SUBTITLE_RUNS, TITLE_TEXT, nav
from yt_playlist.core.bridge import BridgeError
from yt_playlist.integrations.youtube_music_errors import YouTubeMusicResponseError
from yt_playlist.integrations.youtube_music_session import BridgeSession

# ytmusicapi needs an auth blob to build its headers and pass _check_auth for writes. The real auth
# is applied by the extension, so this stub only has to be structurally valid. It carries no secret.
# x-goog-visitor-id is included so construction does not itself trigger a bootstrap GET request to
# fetch a visitor id (ytmusicapi only does that when the header is missing); without it, the first
# frame sent through the bridge would be that bootstrap call rather than the caller's actual request.
STUB_AUTH = {
    "cookie": "SAPISID=stub; __Secure-3PAPISID=stub",
    "authorization": "SAPISIDHASH stub",
    "x-goog-authuser": "0",
    "x-goog-visitor-id": "stub",
    "x-origin": "https://music.youtube.com",
    "content-type": "application/json",
    "user-agent": "Mozilla/5.0",
    "accept": "*/*",
}


class BridgeClient(YTMusic):
    def ensure_playlist_items(self, playlist_id, items, *, exact=False):
        """Give the browser a playlist requirement; never wait for YouTube."""
        frame = {
            'type': 'ensure-playlist-items', 'playlist': playlist_id,
            'context': self.context['context'], 'items': items,
        }
        if exact:
            frame['exact'] = True
        self._session._bridge.send_control(frame)

    def rate_song(self, videoId, rating='INDIFFERENT'):
        """Give the browser a desired YouTube rating; never wait for YouTube."""
        if rating not in {'LIKE', 'DISLIKE', 'INDIFFERENT'}:
            raise ValueError(f'Unsupported rating: {rating}')
        self._session._bridge.send_control({
            'type': 'rate-song', 'videoId': videoId, 'rating': rating,
            'context': self.context['context'],
        })

    def delete_playlist(self, playlistId):
        self.ensure_playlist_items(playlistId, [])
        return super().delete_playlist(playlistId)

    def remove_playlist_items(self, playlistId, videos):
        # Callers may normalize videoId to the saved identity for membership
        # comparison. A substituted occurrence must still be removed using the
        # provider's own removedVideoId paired with its unchanged setVideoId.
        # Translate at the SDK boundary so merge, Undo and mirrors all obey it.
        return super().remove_playlist_items(playlistId, [
            {**row, 'videoId': row['playlistEditVideoId']} if row.get('playlistEditVideoId') else row
            for row in videos])

    def deletion_read_report(self, playlist_id, expected_brand):
        """Report request scope and provider authentication without returning an account profile."""
        from yt_playlist.integrations.youtube_music_playlists import playlist_read_report

        bridge = self._session._bridge
        connection = getattr(bridge, 'connection_id', None)
        delegated = self.context['context']['user'].get('onBehalfOfUser') or None
        scope = {'request_account': 'delegated' if delegated else 'browser_default',
                 'configured_account_matches': delegated == (expected_brand or None),
                 'account_menu': 'not_checked'}
        if not scope['configured_account_matches']:
            return {'scope': scope}
        try:
            account = self.get_account_info()
        except (BridgeError, YTMusicError, KeyError, IndexError, TypeError, ValueError, OSError):
            scope['account_menu'] = 'unverified'
        else:
            scope['account_menu'] = ('authenticated' if isinstance(account, dict) and account.get('accountName')
                                     else 'unverified')
        reads = playlist_read_report(self, playlist_id)
        scope['bridge_connection_unchanged'] = (connection is not None
                                                and connection == getattr(bridge, 'connection_id', None))
        # A valid menu proves authentication for the request context. It does
        # not prove ownership of a target that returned no matching header.
        return {'scope': scope, **reads}

    def get_video_storyboard(self, video_id):
        # get_song intentionally strips storyboards from the player response.
        # Keep this metadata-only read on the same authenticated browser bridge.
        response = self._send_request('player', {'videoId': video_id})
        if (response.get('videoDetails') or {}).get('videoId') != video_id:
            return {}
        return response.get('storyboards') or {}

    def get_song_credits(self, browseId: str):
        """Return parsed credits, or an empty sheet when YouTube reports none."""
        if not browseId or not browseId.startswith("MPTC"):
            raise YTMusicUserError("Invalid song credits browseId provided, must start with MPTC.")

        response = self._send_request("browse", {"browseId": browseId})
        if not isinstance(response, dict) or "error" in response:
            raise YouTubeMusicResponseError("YouTube Music response could not be read")

        sections = nav(response, CREDITS_SECTIONS, none_if_absent=True)
        if sections is None:
            if "responseContext" in response:
                return {"other_sections": []}
            raise YouTubeMusicResponseError("YouTube Music response could not be read")

        credits = {"other_sections": []}
        localized_section_map = self.parser.get_song_credit_section_map()
        for section in sections:
            section_content = section["dismissableDialogContentSectionRenderer"]
            section_local_name: str = nav(section_content, TITLE_TEXT)
            section_snake_case_name = localized_section_map.get(section_local_name)
            section_data = {
                "localized_title": section_local_name,
                "data": [item["text"] for item in nav(section_content, SUBTITLE_RUNS)[::2]],
            }
            if section_snake_case_name is not None:
                credits[section_snake_case_name] = section_data
            else:
                credits["other_sections"].append(section_data)
        return credits

    def get_history(self):
        from yt_playlist.integrations.youtube_music_history import history_snapshot
        return history_snapshot(self)

    def get_playlist(self, playlistId, limit=100, related=False, suggestions_limit=0):
        if limit is not None or related or suggestions_limit:
            return super().get_playlist(playlistId, limit, related, suggestions_limit)
        from yt_playlist.integrations.youtube_music_playlists import complete_playlist
        return complete_playlist(self, playlistId)

    def get_library_playlists(self, limit=25):
        if limit is not None:
            return super().get_library_playlists(limit=limit)
        from yt_playlist.integrations.youtube_music_library import complete_library_playlists
        return complete_library_playlists(self)

    def get_library_albums(self, limit=25, order=None):
        if limit is not None:
            return super().get_library_albums(limit=limit, order=order)
        from yt_playlist.integrations.youtube_music_library import complete_library_albums
        return complete_library_albums(self, order)

    @property
    def history_timezone(self):
        return self._session._bridge.source_timezone


def bridge_client(brand_account_id, bridge) -> BridgeClient:
    # All network I/O is executed by the extension via the bridge session; STUB_AUTH just satisfies
    # ytmusicapi's own construction and auth checks. brand_account_id still selects the identity.
    return BridgeClient(STUB_AUTH, brand_account_id,
                        requests_session=BridgeSession(bridge, identity=brand_account_id))
