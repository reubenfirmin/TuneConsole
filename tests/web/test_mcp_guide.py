"""The in-app MCP instructions must match the installed package."""
from pathlib import Path

from yt_playlist.web.routes import mcp_guide


def test_flatpak_setup_uses_shipped_companion(monkeypatch):
    monkeypatch.delenv('YT_PLAYLIST_CONTAINER', raising=False)
    monkeypatch.setenv('FLATPAK_ID', 'com.tuneconsole.TuneConsole')
    setup = mcp_guide.client_setup('http://127.0.0.1:9000')
    assert setup['kind'] == 'flatpak'
    assert setup['config']['mcpServers']['tuneconsole'] == {
        'command': 'flatpak', 'args': ['run', '--command=yt-playlist-mcp',
                                     'com.tuneconsole.TuneConsole', '--url', 'http://127.0.0.1:9000']}


def test_container_setup_uses_running_container_and_internal_port(monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_CONTAINER', '1')
    monkeypatch.delenv('FLATPAK_ID', raising=False)
    setup = mcp_guide.client_setup('http://127.0.0.1:9000')
    assert setup['kind'] == 'container'
    assert setup['config']['mcpServers']['tuneconsole'] == {
        'command': 'docker', 'args': ['exec', '-i', 'tuneconsole', 'yt-playlist-mcp',
                                   '--url', 'http://127.0.0.1:8765']}
    assert setup['alternate_config']['mcpServers']['tuneconsole']['command'] == 'podman'


def test_macos_setup_uses_companion_next_to_running_app(monkeypatch):
    monkeypatch.delenv('YT_PLAYLIST_CONTAINER', raising=False)
    monkeypatch.delenv('FLATPAK_ID', raising=False)
    monkeypatch.setattr(mcp_guide.sys, 'platform', 'darwin')
    monkeypatch.setattr(mcp_guide.sys, 'frozen', True, raising=False)
    monkeypatch.setattr(mcp_guide.sys, 'executable',
                        '/Applications/TuneConsole.app/Contents/MacOS/yt-playlist')
    setup = mcp_guide.client_setup('http://127.0.0.1:8765')
    assert setup['kind'] == 'macos'
    assert setup['config']['mcpServers']['tuneconsole'] == {
        'command': '/Applications/TuneConsole.app/Contents/MacOS/yt-playlist-mcp',
        'args': ['--url', 'http://127.0.0.1:8765']}


def test_source_setup_uses_current_interpreter(monkeypatch):
    monkeypatch.delenv('YT_PLAYLIST_CONTAINER', raising=False)
    monkeypatch.delenv('FLATPAK_ID', raising=False)
    monkeypatch.setattr(mcp_guide.sys, 'frozen', False, raising=False)
    setup = mcp_guide.client_setup('http://127.0.0.1:8765')
    assert setup['kind'] == 'source'
    assert Path(setup['config']['mcpServers']['tuneconsole']['command']).is_file()
    assert setup['config']['mcpServers']['tuneconsole']['args'] == [
        '-m', 'yt_playlist.mcp_server', '--url', 'http://127.0.0.1:8765']


def test_mcp_guide_route_renders_flatpak_and_container_configs(store, monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    with TestClient(create_app(store, lambda: {}, background_work=False),
                    base_url='http://127.0.0.1') as client:
        monkeypatch.delenv('YT_PLAYLIST_CONTAINER', raising=False)
        monkeypatch.setenv('FLATPAK_ID', 'com.tuneconsole.TuneConsole')
        flatpak = client.get('/mcp').text
        assert 'Ask your agent how to install this config' in flatpak
        assert 'uv sync --extra mcp' not in flatpak
        assert 'flatpak' in flatpak

        monkeypatch.delenv('FLATPAK_ID', raising=False)
        monkeypatch.setenv('YT_PLAYLIST_CONTAINER', '1')
        container = client.get('/mcp').text
        assert 'docker' in container and 'podman' in container and 'Using Podman instead?' in container
