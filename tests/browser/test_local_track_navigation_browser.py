"""Opening a recording from Local uses ordinary page and history scrolling."""
import json
from pathlib import Path
import socket
import wave

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.live_server import LiveServer
from yt_playlist.library.local_music import LocalMusic, file_revision
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


@pytest.fixture
def local_navigation_app(store, tmp_path, monkeypatch):
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    folder = tmp_path / 'music'
    folder.mkdir()
    files = {}
    for index in range(32):
        path = folder / f'Song {index:02}.wav'
        with wave.open(str(path), 'wb') as audio:
            audio.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            audio.writeframes(b'\x00\x01' * 8000)
        files[f'local-song-{index}'] = {
            'root': str(folder), 'file': path.name, 'revision': file_revision(path.stat()),
            'duration': 1, 'title': f'Song {index:02}', 'artist': 'Artist', 'tagged': True,
            'audio_digest': str(index), 'artwork_stream': None,
            'identification': {'verified': True, 'title': f'Song {index:02}', 'artist': 'Artist',
                               'recording_id': f'00000000-0000-4000-8000-{index:012d}',
                               'release_details': []},
        }
    store.tracks.publish_local_music({
        'folders': {str(folder): {'identity': file_revision(folder.stat())[:2], 'indexed': True}},
        'files': files}, 1)
    store.accounts.upsert_account('main', None, True)
    app = create_app(store, dict, background_work=False)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, port=port, log_level='warning'))
        with LiveServer(server, sockets=[sock]):
            yield f'http://127.0.0.1:{port}'


@pytest.mark.parametrize('width', [1440])
def test_scrolled_local_song_opens_at_top_and_back_restores_list(local_navigation_app, page, request, width):
    page.set_viewport_size({'width': width, 'height': 900})
    assert page.goto(f'{local_navigation_app}/library/local').ok
    song = page.locator('.local-track-title').get_by_role('link', name='Song 15', exact=True)
    song.scroll_into_view_if_needed()
    previous_scroll = page.evaluate('scrollY')
    assert previous_scroll > 300
    page.evaluate('window.__localNavigationDocument = true')
    song.click()
    expect(page.locator('.track-detail h1')).to_have_text('Song 15')
    page.wait_for_function('!navigation.transition')
    assert page.evaluate('window.__localNavigationDocument') is True
    assert page.evaluate('scrollY') == 0
    expect(page.locator('.track-detail h1')).to_be_in_viewport()
    expect(page.locator('main')).to_have_css('opacity', '1')
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=output / f'local-to-track-{width}.png')

    page.go_back()
    expect(page).to_have_url(f'{local_navigation_app}/library/local')
    expect(song).to_be_visible()
    page.wait_for_function('!navigation.transition')
    page.wait_for_function('at => Math.abs(scrollY - at) <= 2', arg=previous_scroll)
    assert abs(page.evaluate('scrollY') - previous_scroll) <= 2
    expect(page.locator('main')).to_have_css('opacity', '1')
    page.screenshot(path=output / f'local-back-{width}.png')
    (output / f'local-navigation-{width}.json').write_text(json.dumps({
        'local_scroll': previous_scroll, 'restored_scroll': page.evaluate('scrollY'),
        'same_document': page.evaluate('window.__localNavigationDocument'),
    }))


@pytest.mark.parametrize('width', [1440])
def test_track_history_fragment_and_quiet_refresh_keep_their_positions(local_navigation_app, page, request, width):
    """Challenge the context boundaries excluded from the new-page reset."""
    page.set_viewport_size({'width': width, 'height': 720})
    assert page.goto(f'{local_navigation_app}/library/local').ok
    song = page.locator('.local-track-title').get_by_role('link', name='Song 15', exact=True)
    song.scroll_into_view_if_needed()
    local_scroll = page.evaluate('scrollY')
    song.click()
    expect(page.locator('.track-detail h1')).to_have_text('Song 15')
    page.wait_for_function('!navigation.transition')
    assert page.evaluate('scrollY') == 0
    track_url = page.url
    page.evaluate('window.__reviewNavigationDocument = true')

    page.locator('.track-detail h2').last.scroll_into_view_if_needed()
    track_scroll = page.evaluate('scrollY')
    assert track_scroll > 100
    page.go_back()
    page.wait_for_function('!navigation.transition')
    page.wait_for_function('at => Math.abs(scrollY - at) <= 2', arg=local_scroll)
    page.go_forward()
    expect(page).to_have_url(track_url)
    page.wait_for_function('!navigation.transition')
    page.wait_for_function('at => Math.abs(scrollY - at) <= 2', arg=track_scroll)
    restored_track_scroll = page.evaluate('scrollY')

    # Use the same replace navigation as the existing HTMX HX-Refresh handler.
    page.evaluate("navigation.navigate(location.href, {history: 'replace', info: {refresh: true}}).finished")
    page.wait_for_function('!navigation.transition')
    page.wait_for_function('at => Math.abs(scrollY - at) <= 2', arg=track_scroll)
    refresh_scroll = page.evaluate('scrollY')

    page.evaluate('''() => {
      const target = document.querySelector('.track-detail h2');
      target.id = 'review-versions';
      const link = document.createElement('a');
      link.href = '#review-versions'; link.textContent = 'Review fragment';
      document.querySelector('.track-detail h1').append(link);
    }''')
    page.get_by_role('link', name='Review fragment', exact=True).click()
    expect(page).to_have_url(track_url + '#review-versions')
    expect(page.locator('#review-versions')).to_be_in_viewport()
    assert page.evaluate('window.__reviewNavigationDocument') is True
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=output / f'local-navigation-boundaries-{width}.png')
    (output / f'local-navigation-boundaries-{width}.json').write_text(json.dumps({
        'local_scroll': local_scroll, 'track_scroll': track_scroll,
        'forward_scroll': restored_track_scroll, 'refresh_scroll': refresh_scroll,
        'fragment_scroll': page.evaluate('scrollY'), 'same_document': True,
        'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'browser': page.context.browser.version,
    }, indent=2))
