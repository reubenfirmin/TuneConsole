"""Now Playing controls must confirm output, including after an idle page change."""
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from tests.browser.test_radio_queue_transitions_browser import _use_playlist_mirror, _wait_for_song


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('audible', [True, False], ids=['audible', 'silent'])
def test_idle_now_playing_resume_reports_confirmed_output(installed_bridge, audible):
    from tests.home_fixture_support import returning_listener

    h = installed_bridge
    returning_listener(h.store, 'radio')
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    h.store.tracks.upsert_track('idle-resume', 'Idle song', 'Artist', duration_s=30)
    music = _music(h, f'?v=idle-resume&audible={str(audible).lower()}')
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
        _sample(h, music)
        h.worker.evaluate('tuneConsole.playback.drained')
        page.evaluate('window.playbackStatus.refresh()')
        actual = page.evaluate('''() => ({
            command: window.resumeResult,
            status: window.playbackStatus.snapshot.now_playing,
            progress: window.playbackStatus.progress(),
        })''')
        print({'audible': audible, **actual})
        if audible:
            assert actual['command']['result'] is True
            assert actual['status']['video_id'] == 'idle-resume'
            assert actual['status']['paused'] is False
            expect(card.get_by_role('button', name='Pause', exact=True)).to_be_enabled()
        else:
            assert actual['command']['result'] is False
            assert actual['status']['resume_unverified'] is True
            assert actual['progress']['position'] is None
            expect(card.get_by_role('button', name='Play', exact=True)).to_be_enabled()
    finally:
        page.close()
        music.close()


@pytest.mark.parametrize('installed_bridge', ['full_app', 'full_app_prior_resume_relay'], indirect=True)
@pytest.mark.parametrize('failed_resume', [False, True], ids=['resume-current', 'recover-next'])
def test_now_playing_resumes_idle_radio_episode(installed_bridge, failed_resume):
    from tests.home_fixture_support import returning_listener
    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.library.music_api_composition import music_api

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
        if failed_resume:
            music.evaluate('''() => {
                const video = document.querySelector('video');
                video.src = '/fixture.wav'; video.load();
            }''')
            music.wait_for_function("document.querySelector('video').readyState >= 2")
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
        target = int(failed_resume)
        h.eventually(lambda: h.app.state.ctx.radio.session.position == target,
                     lambda: str({'radio': h.app.state.ctx.radio.status(),
                                  'bridge': h.bridge.now_playing,
                                  'browser': page.evaluate('window.playbackController.state()')}), timeout=20)
        page.wait_for_function('''target => {
            const state = window.playbackController.state();
            return state?.index === target && !state.paused && !state.starting && !state.failed;
        }''', arg=target, timeout=20000)
        page.wait_for_function('window.resumeResult !== undefined')
        _sample(h, music)
        assert h.bridge.now_playing['video_id'] == videos[target]
        assert h.bridge.now_playing['output_ready'] is True
        assert not h.bridge.now_playing.get('resume_unverified')
        assert music.evaluate("!document.querySelector('video').paused")
        if not failed_resume:
            assert music.url == before_url, 'resume must keep the current playable video'
            assert h.bridge.now_playing.get('playback_id') == before_token
        page.evaluate('window.playbackStatus.refresh()')
        expect(card.get_by_role('button', name='Pause', exact=True)).to_be_enabled()
        expect(card.locator('.hs-now-title')).to_have_text(f'Idle song {target}')
        print({'failed_resume': failed_resume, 'position': h.app.state.ctx.radio.session.position,
               'bridge': h.bridge.now_playing, 'command': page.evaluate('window.resumeResult'),
               'browser': page.evaluate('''() => {
                   const radio = Alpine.$data(document.querySelector('.radio-home'));
                   return {current: radio.currentEntry, episodeId: radio.state.episode_id,
                       nativeEntry: window.playbackStatus.snapshot?.now_playing?.queue_entry,
                       rows: Array.from(document.querySelectorAll('.radio-history .srow'), row => ({
                           video: row.dataset.vid, recording: row.dataset.recordingKey,
                           current: row.getAttribute('aria-current')}))};
               }''')})
        expect(page.locator(
            f'.radio-history .srow[aria-current="true"][data-vid="{videos[target]}"]')).to_be_visible()
        page.screenshot(path=f'/tmp/tuneconsole-1897-radio-{target}.png')
    finally:
        page.close()
        music.close()
