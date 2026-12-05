"""The local MCP companion is discoverable and its setup matches the app."""
import json
from importlib.metadata import distribution
from pathlib import Path
import sys

import pytest
from playwright.sync_api import expect

from yt_playlist.mcp_server import create_server


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('width', [1440, 1024])
def test_tools_mcp_guide_shows_working_client_setup(live_app, page, request, width):
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(live_app + '/commands')
    navigation = page.get_by_role('button', name='Navigation menu', exact=True)
    if navigation.is_visible():
        navigation.click()
    page.get_by_role('button', name='Tools').click()
    entry = page.get_by_role('link', name='Local MCP', exact=True)
    expect(entry).to_be_visible()
    page.wait_for_function('''() => document.getAnimations().every(animation =>
        animation.effect.getComputedTiming().iterations === Infinity ||
        animation.playState === 'finished')''')
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'mcp-tools-{width}.png'))
    entry.click()
    expect(page.get_by_role('heading', name='Bring your music to a local assistant')).to_be_visible()
    expect(page.get_by_role('heading', name='Ask your agent how to install this config')).to_be_visible()
    expect(page.get_by_text('uv sync --extra mcp')).to_have_count(0)
    expect(page.get_by_text('Use the companion in your app')).to_have_count(0)
    expect(page.get_by_text('Keep TuneConsole open to play')).to_have_count(0)
    expect(page.get_by_role('link', name='full local MCP guide')).to_have_attribute(
        'href', 'https://github.com/reubenfirmin/TuneConsole/blob/main/docs/mcp.md')

    config_text = page.locator('.mcp-config pre').inner_text()
    config = json.loads(config_text)['mcpServers']['tuneconsole']
    assert config['args'] == ['-m', 'yt_playlist.mcp_server', '--url', live_app]
    assert config['command'] == sys.executable
    assert next(ep for ep in distribution('yt-playlist').entry_points if ep.name == 'yt-playlist-mcp').value == \
        'yt_playlist.mcp_server:main'
    assert create_server.__defaults__[0] == 'http://127.0.0.1:8765'

    page.context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=live_app)
    page.get_by_role('button', name='Copy configuration').click()
    expect(page.get_by_role('button', name='Copied')).to_be_visible()
    assert page.evaluate('navigator.clipboard.readText()') == config_text
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'mcp-guide-{width}.png'), full_page=True)


@pytest.mark.parametrize('format_name,environment,command', [
    ('flatpak', {'FLATPAK_ID': 'com.tuneconsole.TuneConsole'}, 'flatpak'),
    ('container', {'YT_PLAYLIST_CONTAINER': '1'}, 'docker'),
])
def test_installed_guide_uses_included_companion(live_app, page, monkeypatch,
                                                  format_name, environment, command):
    monkeypatch.delenv('FLATPAK_ID', raising=False)
    monkeypatch.delenv('YT_PLAYLIST_CONTAINER', raising=False)
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    page.goto(live_app + '/mcp')
    expect(page.get_by_role('heading', name='Ask your agent how to install this config')).to_be_visible()
    expect(page.get_by_text('uv sync --extra mcp')).to_have_count(0)
    config = json.loads(page.locator('.mcp-config pre').first.inner_text())['mcpServers']['tuneconsole']
    assert config['command'] == command
    if format_name == 'container':
        page.get_by_text('Using Podman instead?').click()
        alternate = json.loads(page.locator('.mcp-config pre').nth(1).inner_text())
        assert alternate['mcpServers']['tuneconsole']['command'] == 'podman'
    else:
        assert config['args'][-1] == live_app
