"""Now Playing controls must confirm output, including after an idle page change."""
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from tests.browser.test_radio_queue_transitions_browser import _use_playlist_mirror, _wait_for_song


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_idle_now_playing_resume_reports_confirmed_output(installed_bridge):
    from tests.home_fixture_support import returning_listener

    h = installed_bridge
    returning_listener(h.store, 'radio')
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    h.store.tracks.upsert_track('idle-resume', 'Idle song', 'Artist', duration_s=30)
    music = _music(h, '?v=idle-resume&audible=true')
    _sample(h, music)
    h.eventually(lambda: (h.bridge.now_playing or {}).get('paused') is True)
    page = h.context.new_page()
    try:
        page.goto(base + '/artists')
        page.goto(base + '/#radio')
        card = page.locator('.global-now-playing')
        expect(card.get_by_role('button', name='Play', exact=True)).to_be_enabled()
        page.evaluate('''() => {
            const controller = window.playbackController;
            const command = controller.command.bind(controller);
            controller.command = async (...args) => {
                const result = await command(...args);
                window.resumeResult = {args, result};
                return result;
            };
        }''')
        card.get_by_role('button', name='Play', exact=True).click()
        page.wait_for_function('window.resumeResult !== undefined')
        music.wait_for_function("!document.querySelector('video').paused")
        _sample(h, music)
        h.worker.evaluate('tuneConsole.playback.drained')
        h.eventually(lambda: (h.bridge.now_playing or {}).get('paused') is False)
        page.evaluate('window.playbackStatus.refresh()')
        actual = page.evaluate('''() => ({
            command: window.resumeResult,
            status: window.playbackStatus.snapshot.now_playing,
            progress: window.playbackStatus.progress(),
        })''')
        assert actual['command']['result'] is True
        assert actual['status']['video_id'] == 'idle-resume'
        assert actual['status']['paused'] is False
        expect(card.get_by_role('button', name='Pause', exact=True)).to_be_enabled()
    finally:
        page.close()
        music.close()


@pytest.mark.parametrize('installed_bridge', ['full_app', 'full_app_prior_resume_relay'], indirect=True)
def test_now_playing_resumes_idle_radio_episode(installed_bridge):
    from tests.home_fixture_support import returning_listener
    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.composition.music_api_composition import music_api

    h = installed_bridge
    _use_playlist_mirror(h)
    returning_listener(h.store, 'radio')
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    videos = ['idlequeue01', 'idlequeue02']
    render_music = h.music_content['render']
    # Native identity must use the mirror's main account and actual song title.
    h.music_content['render'] = lambda: render_music().replace(
        "brand: params.get('brand') || 'brand-A'", "brand: params.get('brand') || ''").replace(
        "title: 'First song'", "title: ({idlequeue01: 'Idle song 0', idlequeue02: 'Idle song 1'})"
        "[params.get('v')] || 'Prior song'")
    for index, video in enumerate(videos):
        h.store.tracks.upsert_track(video, f'Idle song {index}', f'Artist {index}', duration_s=30)
    tracks = h.store.radio_catalog.details(videos)
    playlist = music_api(h.app.state.ctx).create_playlist(CreateMusicPlaylist(
        name='Idle Radio', tracks=[TrackSelection(track_id=tracks[video]['recording_id']) for video in videos]))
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
        page.goto(base + '/artists')
        # The extension can open its own app tab during setup. This journey
        # owns one app document; a second one can acquire its playback lock.
        for tab in h.context.pages:
            if tab != page and tab.url.startswith(base + '/'):
                tab.close()
        page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
        _wait_for_song(music, videos[0])
        query = parse_qs(urlsplit(music.url).query)
        assert query['list'] == [h.store.playlists.get_playlist(started['local_id']).provider_playlist_id]
        assert query['index'] == ['0'] and query['audible'] == ['true']
        page.wait_for_function('window.playbackController.state()?.paused === false')
        h.eventually(lambda: h.app.state.ctx.radio.session.position == 0)
        card = page.locator('.global-now-playing')
        expect(card.locator('.hs-now-title')).to_have_text('Idle song 0')
        card.get_by_role('button', name='Pause', exact=True).click()
        music.wait_for_function("document.querySelector('video').paused")
        _sample(h, music)
        page.goto(base + '/#radio')
        expect(card.get_by_role('button', name='Play', exact=True)).to_be_enabled()
        # A paused native player need not activate the restored queue before
        # Play. Wait for the actual paused song, then exercise that action.
        page.wait_for_function('''videoId => {
            const playing = window.playbackStatus.snapshot?.now_playing;
            return playing?.video_id === videoId && playing.paused === true;
        }''', arg=videos[0])
        before_url = music.url
        before_token = h.bridge.now_playing.get('playback_id')
        assert [tab for tab in h.context.pages if tab.url.startswith(base + '/')] == [page]
        page.evaluate('''() => {
            const controller = window.playbackController;
            const command = controller.command.bind(controller);
            controller.command = async (...args) => {
                const result = await command(...args);
                window.resumeResult = {args, result};
                return result;
            };
        }''')
        card.get_by_role('button', name='Play', exact=True).click()
        music.wait_for_function("!document.querySelector('video').paused", timeout=20000)
        _sample(h, music)
        h.eventually(lambda: h.app.state.ctx.radio.session.position == 0 and
                     (h.bridge.now_playing or {}).get('paused') is False and
                     not (h.bridge.now_playing or {}).get('resume_unverified'), timeout=20)
        page.wait_for_function('window.resumeResult !== undefined')
        assert h.bridge.now_playing['video_id'] == videos[0]
        assert h.bridge.now_playing['output_ready'] is True
        assert not h.bridge.now_playing.get('resume_unverified')
        assert music.evaluate("!document.querySelector('video').paused")
        assert music.url == before_url, 'resume must keep the current playable video'
        assert h.bridge.now_playing.get('playback_id') == before_token
        page.evaluate('window.playbackStatus.refresh()')
        expect(card.get_by_role('button', name='Pause', exact=True)).to_be_enabled()
        expect(card.locator('.hs-now-title')).to_have_text('Idle song 0')
        expect(page.locator(
            f'.radio-history .srow[aria-current="true"][data-vid="{videos[0]}"]')).to_be_visible()
    finally:
        page.close()
        music.close()
