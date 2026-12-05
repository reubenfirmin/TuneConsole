"""Learn a missing video length through the real installed extension relay."""
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from tests.browser.test_radio_queue_transitions_browser import _use_playlist_mirror, _wait_for_song


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_radio_learns_exact_video_length_and_keeps_progress_across_navigation(installed_bridge):
    from tests.home_fixture_support import returning_listener
    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.library.music_api_composition import music_api

    h = installed_bridge
    _use_playlist_mirror(h)
    returning_listener(h.store, 'radio')
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    video_id = 'duration001'
    h.store.tracks.upsert_track(video_id, 'Full length', 'Recording artist')
    track = h.store.radio_catalog.details([video_id])[video_id]
    playlist = music_api(h.app.state.ctx).create_playlist(CreateMusicPlaylist(
        name='Duration Radio', tracks=[TrackSelection(track_id=track['recording_id'])]))
    started = h.app.state.ctx.radio.start(playlist_id=playlist['playlist_id'])
    music = _music(h, '?playing=true&v=prior&audible=true')

    def audible_video(route):
        url = urlsplit(route.request.url)
        query = parse_qs(url.query)
        if 'audible' not in query:
            query['audible'] = ['true']
            route.fulfill(status=302, headers={'Location': urlunsplit(url._replace(query=urlencode(query, doseq=True)))})
        else:
            route.continue_()

    music.route('https://music.youtube.com/watch?*', audible_video)
    page = h.context.new_page()
    try:
        page.set_viewport_size({'width': 1600, 'height': 1000})
        page.goto(base + '/artists')
        page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
        _wait_for_song(music, video_id)
        query = parse_qs(urlsplit(music.url).query)
        assert query['list'] == [h.store.playlists.get_playlist(started['local_id']).provider_playlist_id]
        assert query['index'] == ['0'] and query['audible'] == ['true']
        page.wait_for_function('window.playbackController.state()?.paused === false')
        h.eventually(lambda: h.app.state.ctx.radio.session.position == 0)
        assert h.store.tracks.duration_for_video(video_id) is None
        # YouTube's full response arrives after the initial play. The unchanged
        # track is a heartbeat, so this must not depend on another play event.
        music.evaluate('''() => {
            document.querySelector('ytmusic-player').playerApi.getPlayerResponse = () => ({
                videoDetails: {videoId: fixture.videoId, lengthSeconds: '30'}
            });
        }''')
        _sample(h, music)
        h.eventually(lambda: h.store.tracks.duration_for_video(video_id) == 30)
        assert h.bridge.now_playing['duration'] == 30
        page.evaluate('window.playbackStatus.refresh()')
        page.wait_for_function('window.playbackStatus.progress()?.duration === 30')
        before = page.evaluate('window.playbackStatus.progress().position')
        page.wait_for_function('before => window.playbackStatus.progress().position > before + .25', arg=before)
        page.goto(base + '/#radio')
        expect(page.locator('.radio-history .srow').filter(has_text='Full length')).to_contain_text('0:30')
        page.wait_for_function('window.playbackStatus.progress()?.duration === 30')
        assert page.evaluate('window.playbackStatus.progress().position') > before
        progress = page.locator('.global-now-playing progress')
        expect(progress).to_be_visible()
        expect(progress).to_have_attribute('max', '30')
        assert progress.get_attribute('aria-valuetext').endswith(' of 0:30')
        page.screenshot(path='/tmp/tuneconsole-1898-duration-radio.png')
    finally:
        page.close()
        music.close()


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_track_page_play_learns_length_without_a_radio_session(installed_bridge):
    h = installed_bridge
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    video_id = 'duration002'
    h.store.tracks.upsert_track(video_id, 'Direct play', 'Recording artist')
    music = _music(h, '?playing=true&v=prior')
    page = h.context.new_page()
    try:
        page.goto(base + '/track/' + video_id)
        page.locator('.track-detail-actions .track-play').click()
        music.wait_for_url(f'**/watch?v={video_id}&tcPlayback=*', timeout=20000)
        page.wait_for_function('window.playbackController.state()?.paused === false')
        assert h.app.state.ctx.radio.session is None
        assert h.store.tracks.duration_for_video(video_id) is None

        music.evaluate('''() => {
            document.querySelector('ytmusic-player').playerApi.getPlayerResponse = () => ({
                videoDetails: {videoId: fixture.videoId, lengthSeconds: '30'}
            });
        }''')
        _sample(h, music)
        h.eventually(lambda: h.store.tracks.duration_for_video(video_id) == 30)
        page.evaluate('window.playbackStatus.refresh()')
        page.wait_for_function('window.playbackStatus.progress()?.duration === 30')
        progress = page.locator('.global-now-playing progress')
        expect(progress).to_be_visible()
        expect(progress).to_have_attribute('max', '30')
        page.goto(base + '/artists')
        page.wait_for_function('window.playbackStatus.progress()?.duration === 30')
        page.goto(base + '/track/' + video_id)
        expect(page.locator('main')).to_contain_text('0:30')
    finally:
        page.close()
        music.close()
