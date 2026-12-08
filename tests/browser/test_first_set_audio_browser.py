"""First-set controls reach real media through the installed extension and app player."""
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music  # noqa: F401
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE
from tests.browser.welcome_support import dismiss_welcome
from tests.test_music_search import SongCatalog


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('entry_point', ['song-picker', 'no-account'])
def test_first_set_button_starts_real_media(installed_bridge, entry_point, pytestconfig):
    h = installed_bridge
    artifacts = Path(pytestconfig.getoption('--output'))
    artifacts.mkdir(parents=True, exist_ok=True)
    provider = SongCatalog()
    provider._catalog['exact-song'] = provider.search('favorite')[0]
    h.clients.clear()
    if entry_point == 'song-picker':
        h.clients[h.main] = provider
        h.store.settings.set_setting('last_sync_at', '999')
    else:
        # The extension harness creates two identities by default. This private
        # fixture starts from an ordinary library with no configured account.
        accounts = h.store.accounts.repository
        accounts.replace_accounts([], expected=accounts.account_rows())
        for index in range(6):
            h.store.tracks.upsert_track(f'first-sound-{index}', f'Song {index}', f'Artist {index}',
                                       duration_s=180, available=True)
        assert not h.store.accounts.get_accounts()

    music = _music(h, '?v=prior&known=false')
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    expected = ['exact-song'] if entry_point == 'song-picker' else [f'first-sound-{i}' for i in range(6)]
    script = NATIVE_QUEUE.replace('__INITIAL_QUEUE__', json.dumps(expected)).replace('__HOLD_REFRESH__', 'false')
    music.route('https://music.youtube.com/watch?*', lambda route: route.fulfill(
        content_type='text/html', body=primary + script))
    music.route('https://music.youtube.com/fixture-playlist', lambda route: route.fulfill(json=expected))

    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.set_viewport_size({'width': 1600, 'height': 1100})
    page.route('https://example.com/**', lambda route: route.fulfill(
        path='tests/browser/fixtures/tiny.png', content_type='image/png'))
    launches, generations, api_plays, errors = [], [], [], []
    page.on('request', lambda request: launches.append(request.post_data_json)
            if urlsplit(request.url).path == '/play' else None)
    page.on('request', lambda request: generations.append(parse_qs(request.post_data or ''))
            if urlsplit(request.url).path == '/home/generate' else None)
    page.on('request', lambda request: api_plays.append(request.post_data_json)
            if urlsplit(request.url).path == '/api/music/play' else None)
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(base)
    dismiss_welcome(page)
    if entry_point == 'song-picker':
        page.locator('#artist-start-search').click()
        page.get_by_role('searchbox', name='Search music').fill('favorite')
        page.locator('[data-video-id="exact-song"]').get_by_role(
            'button', name='Add to library:', exact=False).click()
        expect(page.locator('[data-video-id="exact-song"] .music-search-add')).to_have_attribute('aria-pressed', 'true')
        page.get_by_role('button', name='Back to my picks', exact=True).click()
        page.reload()
        expect(page.locator('.artist-start-song')).to_contain_text('A favorite song')
        page.get_by_role('button', name='Find my first set', exact=True).click()
        control = page.get_by_role('button', name='Play my first set', exact=True)
    else:
        control = page.get_by_role('button', name='Start First sounds', exact=True)
    expect(control).to_be_visible()
    selected = control.evaluate('''button => JSON.parse(
      button.closest('section').querySelector('[data-tracks]').dataset.tracks)''')
    selected_videos = [track['video_id'] for track in selected]
    assert set(selected_videos) == set(expected)
    expect(page.locator('#app-page')).to_have_css('opacity', '1')
    page.screenshot(path=artifacts / f'first-set-{entry_point}-ready.png', full_page=True)
    with page.expect_response(lambda response: urlsplit(response.url).path == '/api/music/play') as started:
        control.click()
    response = started.value.json()
    # Play is one-way: the response reports dispatch; actual audio is observed
    # independently below.
    assert response['status'] == 'dispatched', response
    if entry_point == 'song-picker':
        expect(page.get_by_role('heading', name='Your music is on its way.')).to_be_visible()
        open_first_set = page.get_by_role('link', name='Open my first set', exact=True)
        expect(open_first_set).to_be_visible()
        destination_href = open_first_set.get_attribute('href')
    page.wait_for_function('''() => {
      const state = window.playbackController.state();
      return state && !state.starting && !state.paused && !state.failed;
    }''')
    music.wait_for_function('document.querySelector("video").currentTime > 0.2')
    assert music.evaluate('!document.querySelector("video").paused')
    state = page.evaluate('window.playbackController.state()')
    assert state['entry']['videoId'] in expected
    assert h.bridge.now_playing['video_id'] == state['entry']['videoId']
    assert h.bridge.now_playing['output_ready'] is True
    assert len(launches) == 1
    assert len(generations) == 1
    assert json.loads(generations[0]['tracks'][0]) == selected
    saved = h.store.playlists.device_playlist(state['entry']['playlistId'])
    assert [row['primary_video_id'] for row in saved['entries']] == selected_videos
    assert [row['recording_id'] for row in saved['entries']] == [
        h.store.tracks.recording_for_source(video) for video in selected_videos]
    assert api_plays == [{'kind': 'playlist', 'id': saved['id'], 'start_index': 0}]
    # The server adds confirmed native occurrence context to the app player's
    # request. Inspect Music's actual destination, not the pre-dispatch request.
    query = parse_qs(urlsplit(music.url).query)
    if entry_point == 'song-picker':
        # The known first song starts at once; the complete queue is created
        # and attached afterward, so the first URL need not carry a playlist.
        assert query['v'] == [state['entry']['videoId']]
        h.eventually(lambda: provider.created and [row['videoId'] for row in
            provider.get_playlist(provider.created[0][0])['tracks']] == selected_videos,
            lambda: f'complete queue was not created: {provider.created!r}')
        assert destination_href == f"/playlist/{saved['id']}"
        expect(page.locator('#gen-onboard_library')).to_be_visible()
    else:
        assert 'list' not in query and not provider.created
        assert not h.store.accounts.get_accounts()
        page.wait_for_url('**/playlist/*')
        expect(page.locator('#playlist-track-body > tr')).to_have_count(len(saved['entries']))
        expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute(
            'data-vid', state['entry']['videoId'])
    expect(page.locator('#app-page')).to_have_css('opacity', '1')
    page.screenshot(path=artifacts / f'first-set-{entry_point}-playing.png', full_page=True)
    if entry_point == 'song-picker':
        page.goto(base + destination_href)
        expect(page.locator('#playlist-track-body > tr')).to_have_count(len(selected))
        expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute(
            'data-vid', state['entry']['videoId'])
        expect(page.locator('#app-page')).to_have_css('opacity', '1')
        page.screenshot(path=artifacts / 'first-set-song-picker-saved.png', full_page=True)
    assert not errors
    (artifacts / f'first-set-{entry_point}-playback.json').write_text(json.dumps({
        'status': response, 'playback': state, 'launches': launches, 'music_url': music.url,
        'selected': selected, 'generation_requests': generations, 'api_plays': api_plays,
        'saved_entries': saved['entries'], 'page_errors': errors,
        'served_scripts': page.locator('script[src]').evaluate_all('scripts => scripts.map(script => script.src)'),
        'media_time': music.evaluate('document.querySelector("video").currentTime'),
        'browser': h.context.browser.version,
        'provider': 'controlled public Music responses; real media, extension, bridge and app player',
    }, indent=2))
