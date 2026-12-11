"""Stdio MCP companion for an already running TuneConsole application."""
import argparse
import logging
from typing import Any
from urllib.parse import urlsplit

from yt_playlist.core.music_api_contract import AppendMusicPlaylist, CreateMusicPlaylist, PlayMusic, SearchMusic, StartRadio


def create_server(url='http://127.0.0.1:8765', *, transport=None):
    parsed = urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or parsed.hostname not in ('127.0.0.1', 'localhost', '::1')
            or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/')):
        raise ValueError('Use the loopback URL of the running TuneConsole app')
    import httpx
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations
    base = url.rstrip('/') + '/api/music'
    server = MCPServer('TuneConsole', instructions=(
        'Search the catalog before recommending music. Track IDs identify recordings; source IDs identify YouTube videos '
        'or local files. Inspect metadata to distinguish measurements from estimates. Missing scores are null. '
        'Playlist creation, additions and playback change the user\'s app; perform them only at the user\'s request.'))
    read = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
    write = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)

    async def request(method, path, body=None):
        try:
            async with httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
                                         timeout=httpx.Timeout(45, connect=3)) as client:
                response = await client.request(method, base + path, json=body)
            if response.is_error:
                detail = response.json().get('detail', 'The app could not complete this request')
                raise ToolError(str(detail))
            if response.is_redirect:
                raise ToolError('The app redirected the request; check its local URL')
            return response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise ToolError('TuneConsole did not confirm the request. Read current state before retrying a change.') from error

    @server.tool(structured_output=True, annotations=read)
    async def music_capabilities() -> dict[str, Any]:
        """List searchable metrics, units, missing-value rules and playback requirements."""
        return await request('GET', '/capabilities')

    @server.tool(structured_output=True, annotations=read)
    async def search_music(filters: SearchMusic) -> dict[str, Any]:
        """Search tracks, albums or playlists with text, structured filters, or both.

        Track metrics use names such as bpm, loudness, vibe.relax or prediction.relax.
        Vibe fits are 0..1, not probability of liking. Ranges exclude missing data;
        sorting puts nulls last. No implicit score cutoff. All filters are ANDed;
        text matches title, artist OR album. Scope is applied before score filters.
        Follow next_offset to page results; source_id pins an exact playback video.
        """
        return await request('POST', '/search', filters.model_dump(mode='json'))

    @server.tool(structured_output=True, annotations=read)
    async def get_track_metadata(track_id: int) -> dict[str, Any]:
        """Get the shared track.v1 metadata, sources, feedback, measured and estimated scores.

        Each score includes source, version, support and variance where recorded.
        Unknown provenance stays unknown; unavailable attributes are null.
        """
        if track_id <= 0:
            raise ToolError('track_id must be positive')
        return await request('GET', '/tracks/' + str(track_id))

    @server.tool(structured_output=True, annotations=write)
    async def play_music(selection: PlayMusic) -> dict[str, Any]:
        """Play a track, album or playlist through the open app's normal player.

        Preserve saved order. source_id pins one YouTube video for a track; source selects
        local or YouTube. Returns dispatched when a YouTube request is sent;
        playing means the player has observed a start. Do not replay dispatched
        requests while waiting for independent playback observations.
        unavailable/unconfirmed is not success. Do not blindly retry a timed-out play.
        """
        return await request('POST', '/play', selection.model_dump(mode='json'))

    @server.tool(structured_output=True, annotations=write)
    async def create_playlist(playlist: CreateMusicPlaylist) -> dict[str, Any]:
        """Save ordered track selections to a device playlist.

        Device playlists support local files and YouTube sources, including
        explicit repeats. Unsupported entries are reported before creating the
        playlist. An uncertain write must be reconciled, never automatically
        retried. Playlist creation does not start playback.
        """
        return await request('POST', '/playlists', playlist.model_dump(mode='json'))

    @server.tool(structured_output=True, annotations=write)
    async def append_to_playlist(playlist: AppendMusicPlaylist) -> dict[str, Any]:
        """Append ordered tracks to an existing editable playlist, preserving explicit repeats.

        Use the playlist_id returned by search or creation. All sources are
        validated before the single undoable edit. This does not start playback.
        Read current membership before retrying an unconfirmed addition.
        """
        return await request('POST', '/playlists/append', playlist.model_dump(mode='json'))

    @server.tool(structured_output=True, annotations=write)
    async def start_radio(selection: StartRadio) -> dict[str, Any]:
        """Start On Air through its normal session and open app player.

        Choose a starting track_id or playlist_id from search. Omit both to use
        On Air's normal starting-song selection. Streams continue through the
        shared On Air planner. Only playing confirms audio; do not blindly
        retry an unconfirmed start.
        """
        return await request('POST', '/radio/start', selection.model_dump(mode='json'))

    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default='http://127.0.0.1:8765', help='Running app URL (loopback only)')
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    create_server(args.url).run(transport='stdio')


if __name__ == '__main__':
    main()
