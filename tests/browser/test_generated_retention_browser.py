"""The ordinary browser player protects its saved playlist before any listen."""
from queue import Queue
import socket

import pytest
import uvicorn

from tests.live_server import LiveServer
from tests.test_generated_local_playlists import local_case, save_generated, NOW  # noqa: F401
from yt_playlist.library.generated_acquisition import gc_generated_playlists


pytestmark = pytest.mark.browser


def test_loading_and_paused_saved_playlist_is_protected_until_stop_or_disconnect(
        store, local_case, page, monkeypatch):
    player = local_case.app.state.ctx.music_player
    changes = Queue()
    playback = player.playback

    def observed(socket, playlist):
        playback(socket, playlist)
        changes.put(player.protected_playlists())

    monkeypatch.setattr(player, 'playback', observed)

    def received(expected):
        while changes.get(timeout=5) != expected:
            pass

    pid = save_generated(store, local_case)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        base = f'http://127.0.0.1:{listener.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(local_case.app, log_level='warning'))
        with LiveServer(server, sockets=[listener]):
            page.goto(base + f'/playlist/{pid}')
            page.wait_for_function('window.playbackController !== undefined')
            received(set())
            requests = []
            page.route('**/local-audio/**', lambda route: requests.append(route))
            page.evaluate('(id) => { window.tcPlayPlaylist(id); }', pid)
            page.wait_for_function('(id) => window.playbackController.state()?.starting && '
                                   'window.playbackController.state()?.entry.playlistId === id', arg=pid)
            received({pid})
            assert not store.conn.execute('SELECT 1 FROM play_events').fetchone()
            assert gc_generated_playlists(store, {}, NOW, protected_playlists=player.protected_playlists) == []

            page.wait_for_function('Boolean(document.querySelector("audio")?.src?.includes("local-audio"))')
            page.unroute('**/local-audio/**')
            page.wait_for_function('!window.playbackController.state()?.starting')
            page.evaluate("window.playbackController.command('pause')")
            page.wait_for_function('window.playbackController.state()?.paused')
            assert player.protected_playlists() == {pid}
            # Even if an actual listen qualified, it is outside this sweep's window.
            later = NOW + 8 * 86400
            assert gc_generated_playlists(store, {}, later,
                protected_playlists=player.protected_playlists) == []
            page.evaluate('window.playbackController.stop()')
            received(set())
            assert len(gc_generated_playlists(store, {}, later,
                protected_playlists=player.protected_playlists)) == 1

            pid = save_generated(store, local_case, 'Another mix')
            page.evaluate('(id) => window.tcPlayPlaylist(id)', pid)
            received({pid})
            page.evaluate("window.playbackController.command('pause')")
            page.close()
            received(set())
            assert len(gc_generated_playlists(store, {}, later,
                protected_playlists=player.protected_playlists)) == 1
