"""Song handoffs must not mistake the player's own pause for listener intent."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401


pytestmark = pytest.mark.browser
CONTROLLER = Path('src/yt_playlist/web/static/playback-controller.js')


def _wait_for_song(page, video_id, *, timeout=20000):
    # Playlist-backed playback adds list/index parameters before the token.
    # Recovery still requires the exact song and an app-issued playback token.
    def matches(url):
        parsed = urlsplit(url)
        query = parse_qs(parsed.query)
        return parsed.path == '/watch' and query.get('v') == [video_id] and bool(query.get('tcPlayback'))

    page.wait_for_url(matches, timeout=timeout)


def _use_playlist_mirror(h):
    from tests.test_playlist_mirroring import MirrorClient

    # FakeClient deliberately drops uploads outside its fixed catalog. These
    # tests create songs after startup, so use the ordinary writable provider
    # fixture and retain its remote playlist across backend restarts.
    if not hasattr(h, 'on_air_provider'):
        h.on_air_provider = MirrorClient()
    h.app.state.ctx.client_provider = lambda: {h.main: h.on_air_provider}


@pytest.mark.parametrize('bridge_bootstrap', ['full_app'])
@pytest.mark.parametrize('reload_page', [False, True], ids=['same-page', 'page-reloaded'])
@pytest.mark.parametrize('slow_reply', [False, True], ids=['saved-successor', 'continuation-timeout'])
@pytest.mark.parametrize('end_before_join', [False, True], ids=['joined-before-end', 'end-during-rejoin'])
def test_native_radio_ends_after_backend_restart_while_planning_is_blocked(
        request, slow_reply, end_before_join, reload_page, bridge_bootstrap, pytestconfig):
    from tests.browser_deadline import supervise_journey

    # Keep the real extension, backend restart and actual media endings inside
    # an owned process group. A blocked server must not strand pytest teardown.
    report = Path('build/on-air-backend-restart-reports') / request.node.name
    if not supervise_journey(request, 'chromium', report, seconds=110):
        return
    _native_radio_ends_after_backend_restart_while_planning_is_blocked(
        request.getfixturevalue('installed_bridge'), request.getfixturevalue('monkeypatch'),
        slow_reply, end_before_join, reload_page, pytestconfig)


def _native_radio_ends_after_backend_restart_while_planning_is_blocked(
        installed_bridge, monkeypatch, slow_reply, end_before_join, reload_page, pytestconfig):
    import threading
    import time

    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.library.music_api_composition import music_api

    h = installed_bridge
    _use_playlist_mirror(h)
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    videos = [f'restart{index:04d}' for index in range(4)]
    for index, video in enumerate(videos):
        h.store.tracks.upsert_track(video, f'Restart song {index}', f'Artist {index}', duration_s=30)
    tracks = h.store.radio_catalog.details(videos)
    playlist = music_api(h.app.state.ctx).create_playlist(CreateMusicPlaylist(
        name='On Air restart queue',
        tracks=[TrackSelection(track_id=tracks[video]['recording_id']) for video in videos]))
    started = h.app.state.ctx.radio.start(playlist_id=playlist['playlist_id'])
    page = h.context.new_page()
    page.goto(base + '/artists')
    music = _music(h, '?playing=true&v=prior')
    for tab in h.context.pages:
        if tab != page and tab.url.startswith(base):
            tab.close()
    page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
    _wait_for_song(music, videos[0])
    page.wait_for_function('window.playbackController.state()?.paused === false')
    h.eventually(lambda: h.app.state.ctx.radio.session.position == 0)

    # Keep the browser, its playback owner and native output alive while the
    # backend loses all in-memory session and end-packet state.
    gate, loading = threading.Event(), threading.Event()
    rejoin_gate, rejoin_loading = threading.Event(), threading.Event()
    retry = threading.Event()
    attempts, requests, failures = [], [], []
    from yt_playlist.web import radio_persistence, radio_session
    factory = radio_session.RadioCandidates
    load = radio_persistence.RadioPersistence.load

    def delayed_rejoin(self):
        rejoin_loading.set()
        assert rejoin_gate.wait(30), 'test did not release the saved-session load'
        return load(self)

    def cold_planner(*args, **kwargs):
        loading.set()
        assert gate.wait(30), 'test did not release the cold planner'
        return factory(*args, **kwargs)

    monkeypatch.setattr(radio_session, 'RadioCandidates', cold_planner)
    if end_before_join:
        monkeypatch.setattr(radio_persistence.RadioPersistence, 'load', delayed_rejoin)
    try:
        h.restart_backend()
        _use_playlist_mirror(h)
        radio = h.app.state.ctx.radio
        if end_before_join:
            assert rejoin_loading.wait(10), 'the new backend did not begin rejoining On Air'
        else:
            h.eventually(lambda: radio.session is not None and radio.session.monitoring)
        if reload_page:
            page.reload()
            try:
                # Native playback can adopt the restored queue before this
                # wait starts, clearing the transient restored flag.
                page.wait_for_function('''expected => {
                    const state = window.playbackController?.state();
                    return state?.entry?.radio?.episode_id === expected.episode &&
                        state.entry.occurrenceId === expected.occurrence &&
                        state.entry.videoId === expected.video && state.index === 0 &&
                        !state.pauseRequested && !state.failed;
                }''', arg={'episode': started['episode_id'],
                           'occurrence': started['entries'][0]['occurrenceId'], 'video': videos[0]})
            except PlaywrightTimeoutError:
                pytest.fail(str(page.evaluate('''() => ({
                    state: window.playbackController?.state(),
                    saved: localStorage.getItem('tuneconsole.playback.queue'),
                    status: window.playbackStatus?.snapshot,
                })''')))
        transition = radio.recording_transition
        page.on('request', lambda request: requests.append({
            'body': request.post_data_json, 'at': time.monotonic()})
            if urlsplit(request.url).path == '/radio/continue' else None)
        page.on('requestfailed', lambda request: failures.append({
            'body': request.post_data_json, 'at': time.monotonic(), 'error': request.failure})
            if urlsplit(request.url).path == '/radio/continue' else None)

        def continuation(episode, occurrence, **kwargs):
            if not kwargs.get('advance'):
                return transition(episode, occurrence, **kwargs)
            attempt = {'episode': episode, 'occurrence': occurrence, 'at': time.monotonic()}
            attempts.append(attempt)
            if slow_reply and len(attempts) == 1:
                # The saved-successor fast path bypasses recordings.advance.
                # Hold the actual request until its timeout causes a retry.
                assert retry.wait(15), 'the browser did not retry the timed-out continuation'
            elif slow_reply and occurrence == started['entries'][0]['occurrenceId']:
                retry.set()
            result = transition(episode, occurrence, **kwargs)
            attempt.update(entries=[entry['occurrenceId'] for entry in result['entries']],
                           finished=time.monotonic())
            return result

        monkeypatch.setattr(radio, 'recording_transition', continuation)
        for index in range(2):
            music.wait_for_function('window.fixture && window.__tcNowPoller')
            music.evaluate('''async () => {
                const video = document.querySelector('video');
                video.loop = false;
                video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
                await video.play();
            }''')
            music.wait_for_function("document.querySelector('video').currentTime > .05")
            _sample(h, music)
            music.locator('video').evaluate('video => { video.currentTime = 29.5; }')
            if end_before_join and index == 0:
                music.wait_for_function("document.querySelector('video').ended")
                rejoin_gate.set()
            _wait_for_song(music, videos[index + 1], timeout=25000)
            page.wait_for_function('''index => {
                const state = window.playbackController.state();
                return state?.index === index && !state.paused && !state.starting && !state.failed;
            }''', arg=index + 1, timeout=15000)
            music.wait_for_function("!document.querySelector('video').paused")
            _sample(h, music)
            h.eventually(lambda: radio.session.position == index + 1)
            assert h.bridge.now_playing['video_id'] == videos[index + 1]
            assert h.bridge.now_playing['output_ready']
            assert page.evaluate('window.playbackController.state().entry.occurrenceId') == started['entries'][index + 1]['occurrenceId']
            assert radio.session.episode_id == started['episode_id']
        assert radio.session is not None and radio.session.monitoring
        assert loading.is_set(), 'the continuation was not challenged by cold background planning'
        assert len(attempts) >= (3 if slow_reply else 2)
        for index in range(2):
            occurrence = started['entries'][index]['occurrenceId']
            assert any(request['body']['occurrence_id'] == occurrence and
                       request['body']['episode_id'] == started['episode_id'] for request in requests)
            returned = [attempt for attempt in attempts if attempt['occurrence'] == occurrence]
            assert returned and all(attempt['entries'] == [started['entries'][index + 1]['occurrenceId']]
                                    for attempt in returned)
        if slow_reply:
            first = started['entries'][0]['occurrenceId']
            assert retry.is_set()
            assert sum(request['body']['occurrence_id'] == first for request in requests) >= 2
            assert any(failure['body']['occurrence_id'] == first for failure in failures)
            assert attempts[0]['finished'] >= attempts[1]['at']
        saved = h.store.playlists.device_playlist(started['local_id'])
        assert [row['id'] for row in saved['entries']] == [entry['occurrenceId'] for entry in started['entries']]
        # Both actual endings above must progress while preparation is still
        # blocked. Once it can finish, the same worker saves the observed
        # position/history; returning a successor alone must not mark it heard.
        assert not gate.is_set()
        gate.set()
        h.eventually(lambda: radio.persistence.load()['position'] == 2)
        checkpoint = radio.persistence.load()
        assert [track['key'] for track in checkpoint['heard']] == [
            entry['recordingKey'] for entry in started['entries'][:3]]
        assert checkpoint['transition'] == 2
    finally:
        retry.set()
        rejoin_gate.set()
        gate.set()
        report = Path(pytestconfig.getoption('--output'))
        report.mkdir(parents=True, exist_ok=True)
        (report / f'restart-{end_before_join}-{slow_reply}-{reload_page}.json').write_text(json.dumps({
            'attempts': attempts, 'requests': requests, 'failures': failures,
            'saved_occurrences': [entry['occurrenceId'] for entry in started['entries']],
        }, indent=2))
        music.close()
        page.close()


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_native_radio_end_while_backend_is_offline_rejoins_saved_successor(installed_bridge):
    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.library.music_api_composition import music_api

    h = installed_bridge
    _use_playlist_mirror(h)
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    videos = ['offline0001', 'offline0002']
    for index, video in enumerate(videos):
        h.store.tracks.upsert_track(video, f'Offline song {index}', f'Artist {index}', duration_s=30)
    tracks = h.store.radio_catalog.details(videos)
    playlist = music_api(h.app.state.ctx).create_playlist(CreateMusicPlaylist(
        name='On Air offline completion',
        tracks=[TrackSelection(track_id=tracks[video]['recording_id']) for video in videos]))
    started = h.app.state.ctx.radio.start(playlist_id=playlist['playlist_id'])
    page = h.context.new_page()
    page.goto(base + '/artists')
    music = _music(h, '?playing=true&v=prior')
    try:
        for tab in h.context.pages:
            if tab not in (page, music) and tab.url.startswith(base):
                tab.close()
        page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
        _wait_for_song(music, videos[0])
        page.wait_for_function('window.playbackController.state()?.paused === false')
        h.eventually(lambda: h.app.state.ctx.radio.session.position == 0)
        music.wait_for_function('window.fixture && window.__tcNowPoller')
        music.evaluate('''async () => {
            const video = document.querySelector('video');
            video.loop = false;
            video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
            await video.play();
        }''')
        music.wait_for_function("document.querySelector('video').currentTime > .05")
        _sample(h, music)

        def finish_offline():
            music.locator('video').evaluate('video => { video.currentTime = 29.5; }')
            music.wait_for_function("document.querySelector('video').ended", timeout=10000)

        h.restart_backend(while_offline=finish_offline)
        _use_playlist_mirror(h)
        _wait_for_song(music, videos[1], timeout=25000)
        page.wait_for_function('''() => {
            const state = window.playbackController.state();
            return state?.index === 1 && !state.paused && !state.starting && !state.failed;
        }''', timeout=15000)
        h.eventually(lambda: h.app.state.ctx.radio.session.position == 1)
        assert h.app.state.ctx.radio.session.episode_id == started['episode_id']
    finally:
        music.close()
        page.close()


@pytest.mark.parametrize('failure', ['http-error', 'rejected'])
@pytest.mark.parametrize('recovery', ['automatic', 'paused-then-play', 'after-navigation'])
def test_on_air_retries_uncertain_continuation_until_saved_successor_plays(page, failure, recovery):
    remote = {'playing': None, 'sequence': 0, 'allow': False, 'attempts': 0}
    starts = []
    entries = [{'source': 'youtube', 'videoId': f'song-{index}', 'playlistId': 1,
                'occurrenceId': index + 1, 'recordingId': index + 1,
                'radio': {'episode_id': 'current-radio'}} for index in range(2)]

    def respond(route):
        path = route.request.url.partition('http://localhost:18773')[2]
        if path == '/':
            route.fulfill(content_type='text/html', body='<title>On Air continuation</title>')
        elif path == '/play':
            video = route.request.post_data_json['url'].partition('?v=')[2]
            starts.append(video)
            remote['playing'] = {'video_id': video, 'playback_id': f'play-{len(starts)}',
                                 'paused': False, 'output_ready': True}
            route.fulfill(json={'ok': True, 'playback_id': remote['playing']['playback_id']})
        elif path == '/bridge/track-end':
            remote['sequence'] += 1
            route.fulfill(json={'connected': True, 'seen_at': remote['sequence'],
                                'playing': remote['playing'], 'last_end': None})
        elif path == '/home/tv/takeover':
            remote['playing'].update(paused=True, output_ready=False)
            route.fulfill(json={'ok': True})
        elif path == '/radio/continue':
            assert route.request.post_data_json['occurrence_id'] == 1
            remote['attempts'] += 1
            if not remote['allow'] and failure == 'http-error':
                route.fulfill(status=500, json={'detail': 'checkpoint unavailable'})
            elif not remote['allow']:
                route.fulfill(json={'ok': False, 'entries': [], 'episode_id': 'current-radio'})
            else:
                route.fulfill(json={'ok': True, 'entries': [entries[1]]})
        elif path.startswith('/playback/playlist/'):
            occurrence = int(path.split('/')[4].split('?')[0])
            route.fulfill(json={'entry': entries[occurrence - 1]})
        else:
            route.fulfill(json={'ok': True})

    page.route('http://localhost:18773/**', respond)
    page.goto('http://localhost:18773/')
    page.add_script_tag(content=CONTROLLER.read_text())
    page.evaluate('''() => {
        window.__continueFinished = 0;
        const nativeFetch = window.fetch;
        window.fetch = async (...args) => {
            const response = await nativeFetch(...args);
            if (String(args[0]).includes('/radio/continue')) window.__continueFinished++;
            return response;
        };
    }''')
    page.evaluate('entries => { void window.playbackController.play(entries); }', entries[:1])
    try:
        page.wait_for_function('window.playbackController.state()?.paused === false', timeout=5000)
    except PlaywrightTimeoutError:
        pytest.fail(str({'state': page.evaluate('window.playbackController.state()'), 'starts': starts,
                         'remote': remote, 'saved': page.evaluate("localStorage.getItem('tuneconsole.playback.queue')")}))
    page.evaluate('''playing => { void window.playbackController.observeYouTube({connected: true,
        now_playing: {...playing, ended: true, paused: true, output_ready: false,
                      snapshot_age: 0}}, performance.now()); }''', remote['playing'])
    page.wait_for_function('count => window.__continueFinished >= count',
                           arg=3 if failure == 'http-error' else 1, timeout=7000)
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        const saved = JSON.parse(localStorage.getItem('tuneconsole.playback.queue'));
        return state?.paused && !state.failed && state.entry.occurrenceId === 1
            && state.upNext.length === 0 && saved?.entries.length === 1;
    }''', timeout=7000)
    assert remote['attempts'] == (3 if failure == 'http-error' else 1)
    if recovery == 'paused-then-play':
        page.evaluate("() => { void window.playbackController.command('pause'); }")
        page.wait_for_function('window.playbackController.state()?.pauseRequested === true')
    remote['allow'] = True
    if recovery == 'paused-then-play':
        page.wait_for_timeout(1800)
        assert remote['attempts'] == (3 if failure == 'http-error' else 1)
        page.evaluate("() => { void window.playbackController.command('play'); }")
    elif recovery == 'after-navigation':
        page.reload()
        page.add_script_tag(content=CONTROLLER.read_text())
        assert page.evaluate('window.playbackController.state()?.entry.occurrenceId') == 1
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        return state?.entry.occurrenceId === 2 && !state.paused && !state.failed;
    }''', timeout=7000)
    assert starts == ['song-0', 'song-1']
    assert remote['attempts'] == (4 if failure == 'http-error' else 2)


@pytest.mark.parametrize('transition', ['end-event', 'end-heartbeat', 'end-status', 'pause-before-end', 'next-button'])
@pytest.mark.parametrize('pause_at', [None, 2], ids=['continuous', 'listener-pauses'])
def test_on_air_keeps_playing_across_consecutive_source_handoffs(page, transition, pause_at):
    remote = {'playing': None, 'sequence': 0, 'last_end': None}
    stops, continuations, starts = [], [], []
    entries = [{'source': 'youtube', 'videoId': f'song-{index}', 'playlistId': 1,
                'occurrenceId': index + 1, 'recordingId': index + 1,
                'radio': {'episode_id': 'current-radio'}} for index in range(5)]

    def respond(route):
        path = route.request.url.partition('http://localhost:18773')[2]
        if path == '/':
            route.fulfill(content_type='text/html', body='<title>On Air transitions</title>')
        elif path == '/play':
            video = route.request.post_data_json['url'].partition('?v=')[2]
            starts.append(video)
            remote['playing'] = {'video_id': video, 'playback_id': f'play-{len(starts)}',
                                 'paused': False, 'output_ready': True}
            route.fulfill(json={'ok': True, 'playback_id': remote['playing']['playback_id']})
        elif path == '/bridge/track-end':
            remote['sequence'] += 1
            route.fulfill(json={'connected': True, 'seen_at': remote['sequence'],
                                'playing': remote['playing'], 'last_end': remote['last_end']})
        elif path == '/radio/continue':
            occurrence = route.request.post_data_json['occurrence_id']
            continuations.append(occurrence)
            route.fulfill(json={'ok': True, 'entries': [entries[occurrence]]})
        elif path.startswith('/playback/playlist/'):
            occurrence = int(path.split('/')[4].split('?')[0])
            route.fulfill(json={'entry': entries[occurrence - 1]})
        elif path == '/home/tv/takeover':
            stops.append(route)
        else:
            route.fulfill(json={'ok': True})

    page.route('http://localhost:18773/**', respond)
    page.goto('http://localhost:18773/')
    page.add_script_tag(content=CONTROLLER.read_text())
    page.evaluate('entries => { void window.playbackController.play(entries); }', entries[:1])
    page.wait_for_function('window.playbackController.state()?.paused === false')

    for index in range(4):
        if transition == 'pause-before-end':
            # The native pause can precede the song-finished observation. It
            # changes displayed state, but is not an explicit queue Pause.
            page.evaluate('''playing => window.playbackController.observeYouTube({connected: true,
                now_playing: {...playing, ended: false, paused: true, output_ready: true,
                              snapshot_age: 0}}, performance.now())''', remote['playing'])
        with page.expect_request('**/home/tv/takeover'):
            if transition == 'end-event':
                remote['last_end'] = {'video_id': entries[index]['videoId'],
                                      'playback_id': remote['playing']['playback_id'],
                                      'sequence': index + 1}
            elif transition in ('end-heartbeat', 'pause-before-end'):
                remote['playing'].update(ended=True, paused=True, output_ready=False)
            elif transition == 'end-status':
                page.evaluate('''playing => { void window.playbackController.observeYouTube({connected: true,
                    now_playing: {...playing, ended: true, paused: true, output_ready: false,
                                  snapshot_age: 0}}, performance.now()); }''', remote['playing'])
            else:
                page.evaluate("() => { void window.playbackController.command('next'); }")
        # The extension reports the pause used to release the outgoing source
        # before the pause command returns. It is not a queue pause request.
        page.evaluate('''playing => window.playbackController.observeYouTube({connected: true,
            now_playing: {...playing, paused: true, snapshot_age: 0}}, performance.now())''', remote['playing'])
        if index == pause_at:
            page.evaluate("() => { void window.playbackController.command('pause'); }")
        stops.pop(0).fulfill(json={'ok': True})
        if index == pause_at:
            page.wait_for_function('''index => {
                const state = window.playbackController.state();
                return state?.index === index && state.paused && state.pauseRequested;
            }''', arg=index + 1)
            assert starts == [entry['videoId'] for entry in entries[:index + 1]]
            page.evaluate("() => { void window.playbackController.command('play'); }")
        page.wait_for_function('''index => {
            const state = window.playbackController.state();
            return state?.index === index && !state.starting && !state.paused;
        }''', arg=index + 1, timeout=3000)
        assert starts == [entry['videoId'] for entry in entries[:index + 2]]
        assert continuations == list(range(1, index + 2))


@pytest.mark.parametrize('identity', ['matching', 'stale', 'tokenless', 'mismatched-player'])
def test_native_start_of_an_alternate_video_requires_its_document_token(installed_bridge, identity):
    h = installed_bridge
    token = '0123456789abcdef0123456789abcdef'
    music = _music(h, f'?v=alternate01&tcPlayback={token}')
    if identity == 'mismatched-player':
        music.evaluate('''() => {
            fixture.videoId = 'unrelated01';
            fixture.setBar(); fixture.setRating(); fixture.setMedia(); fixture.sample();
        }''')
    _sample(h, music)
    target = {'type': 'ensure-playing', 'videoId': 'requested01'}
    if identity != 'tokenless':
        target['playbackId'] = token if identity != 'stale' else 'f' * 32
    reply = h.worker.evaluate('''async ({url, target}) => {
        const tab = (await chrome.tabs.query({})).find(tab => tab.url === url);
        return chrome.tabs.sendMessage(tab.id, target);
    }''', {'url': music.url, 'target': target})
    assert reply['playing'] is (identity == 'matching')
    assert music.locator('video').evaluate('video => video.paused') is (identity != 'matching')
    if identity == 'matching':
        assert reply['videoId'] == 'alternate01' and reply['playbackId'] == token
    music.close()


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('completion', ['media-end', 'song-end', 'alternate-video'])
def test_consecutive_native_ends_continue_through_the_installed_extension(installed_bridge, monkeypatch, completion):
    h = installed_bridge
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.goto(base + '/artists')
    music = _music(h, '?playing=true&v=prior')
    h.eventually(lambda: (h.bridge.now_playing or {}).get('video_id') == 'prior')
    videos = [f'song{index:07d}' for index in range(4)]
    output_videos = videos
    if completion == 'alternate-video':
        output_videos = [f'alt{index:08d}' for index in range(4)]
        alternates = dict(zip(videos, output_videos))

        def substitute_video(route):
            url = urlsplit(route.request.url)
            query = parse_qs(url.query)
            alternate = alternates.get(query.get('v', [None])[0])
            if alternate:
                # A real document navigation preserves the app-issued token,
                # while YouTube supplies a different video for its output.
                query['v'] = [alternate]
                route.fulfill(status=302, headers={
                    'Location': urlunsplit(url._replace(query=urlencode(query, doseq=True))),
                })
            else:
                route.continue_()

        music.route('https://music.youtube.com/watch?*', substitute_video)
    entries = [{'source': 'youtube', 'videoId': video} for video in videos]
    page.evaluate('entries => { void window.playbackController.play(entries); }', entries)
    dropped = []

    for index, video_id in enumerate(output_videos[:-1]):
        _wait_for_song(music, video_id)
        music.wait_for_function('window.fixture && window.__tcNowPoller')
        _sample(h, music)
        try:
            page.wait_for_function('''index => {
                const state = window.playbackController.state();
                return state?.index === index && !state.paused && !state.starting;
            }''', arg=index, timeout=15000)
        except PlaywrightTimeoutError:
            pytest.fail(str({'index': index, 'state': page.evaluate('window.playbackController.state()'),
                             'remote': h.bridge.now_playing, 'music_url': music.url,
                             'player_paused': music.locator('video').evaluate('video => video.paused')}))
        if index == 1:
            # Lose both explicit end packets, while retaining real sensor
            # presence and the real browser/extension/WebSocket transport.
            monkeypatch.setattr(h.bridge, 'track_ended', lambda video, _: dropped.append(video))
            # Extension installation can open its own Home tab. This case is
            # navigation in one app document, not a competing-tab ownership
            # handoff; keep that automatic install tab out of this scenario.
            for tab in h.context.pages:
                if tab != page and tab.url.startswith(base):
                    tab.close()
            # Replace the app document during the second song. Its first live
            # status will be completion, rather than an output-ready heartbeat.
            page.route('**/bridge/status', lambda route: route.fulfill(json={'connected': False}))
            page.goto(base + '/taste')
            assert page.evaluate('window.playbackController.state().paused')
        if completion == 'song-end':
            # YouTube can pause its continuing media stream at a song boundary.
            # First deliver that pause without end evidence, as in the installed
            # incident; then let its API confirm the song has finished.
            music.evaluate('''() => {
                document.querySelector('ytmusic-player').playerApi.getPlayerState = () => 2;
                const video = document.querySelector('video');
                // Hold YouTube's paused song boundary while a startup nudge
                // may still be settling. Its later ended sample is separate.
                video.addEventListener('play', () => video.pause());
                video.pause();
                fixture.sample();
            }''')
            try:
                page.wait_for_function('window.playbackController.state()?.paused === true', timeout=5000)
            except PlaywrightTimeoutError:
                pytest.fail(str({'paused_index': index, 'state': page.evaluate('window.playbackController.state()'),
                                 'remote': h.bridge.now_playing, 'music_url': music.url}))
            assert not music.locator('video').evaluate('video => video.ended')
            assert (h.bridge.now_playing or {}).get('ended') is False
            music.evaluate('''() => {
                document.querySelector('ytmusic-player').playerApi.getPlayerState = () => 0;
                fixture.sample();
            }''')
            if index == 1:
                h.eventually(lambda: (h.bridge.now_playing or {}).get('ended') is True)
                page.unroute('**/bridge/status')
            page.wait_for_function('''index => {
                const state = window.playbackController.state();
                return state?.index === index && !state.paused && !state.starting && !state.failed;
            }''', arg=index + 1, timeout=20000)
            continue
        music.evaluate('''async () => {
            const video = document.querySelector('video');
            video.loop = false;
            video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
            video.addEventListener('ended', event => {
                if (event.isTrusted) localStorage.setItem('native-completion', fixture.videoId);
            }, {once: true});
            await video.play();
        }''')
        music.wait_for_function("document.querySelector('video').currentTime > .05")
        _sample(h, music)
        music.locator('video').evaluate('video => { video.currentTime = 29.5; }')
        if index == 1:
            h.eventually(lambda: (h.bridge.now_playing or {}).get('ended') is True)
            page.unroute('**/bridge/status')
        try:
            page.wait_for_function('''index => {
                const state = window.playbackController.state();
                return state?.index === index && !state.paused && !state.starting && !state.failed;
            }''', arg=index + 1, timeout=20000)
        except PlaywrightTimeoutError:
            pytest.fail(str({'completed_index': index, 'state': page.evaluate('window.playbackController.state()'),
                             'remote': h.bridge.now_playing, 'dropped': dropped,
                             'documents': [{'url': tab.url, 'state': tab.evaluate('window.playbackController?.state()')}
                                           for tab in h.context.pages if tab.url.startswith(base)],
                             'locks': page.evaluate('navigator.locks.query()'),
                             'player': music.evaluate('''() => ({id: fixture.videoId,
                               position: document.querySelector('video').currentTime,
                               paused: document.querySelector('video').paused,
                               ended: document.querySelector('video').ended})''')}))
        assert music.evaluate("localStorage.getItem('native-completion')") == video_id
        if index >= 1:
            assert video_id in dropped
    assert len(h.worker.evaluate('tuneConsole.tabs.list()')) == 1
    music.close()
    page.close()


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('recovery', ['native-end', 'stream-play'])
def test_native_radio_recovers_after_browser_misses_start_confirmation(installed_bridge, monkeypatch, recovery):
    """Native completion and explicit stream Play recover a missed ready heartbeat."""
    from tests.home_fixture_support import returning_listener
    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.library.music_api_composition import music_api

    h = installed_bridge
    _use_playlist_mirror(h)
    render_music = h.music_content['render']
    # Match the mirror's main account so native output identifies its occurrence.
    h.music_content['render'] = lambda: render_music().replace(
        "brand: params.get('brand') || 'brand-A'", "brand: params.get('brand') || ''")
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    videos = ['missed00001', 'missed00002']
    for index, video in enumerate(videos):
        h.store.tracks.upsert_track(video, f'Missed song {index}', f'Artist {index}', duration_s=30)
    tracks = h.store.radio_catalog.details(videos)
    playlist = music_api(h.app.state.ctx).create_playlist(CreateMusicPlaylist(
        name='On Air missed confirmation',
        tracks=[TrackSelection(track_id=tracks[video]['recording_id']) for video in videos]))
    started = h.app.state.ctx.radio.start(playlist_id=playlist['playlist_id'])
    if recovery == 'stream-play':
        returning_listener(h.store, 'radio')
    page = h.context.new_page()
    page.goto(base + ('/#radio' if recovery == 'stream-play' else '/artists'))
    page.clock.install()
    music = _music(h, '?playing=true&v=prior')
    dropped = []
    try:
        # The extension and bridge still see actual output. Hide both app
        # observation paths so status polling cannot repair this deliberate
        # missed confirmation before its recovery action is exercised.
        page.route('**/bridge/track-end', lambda route: route.fulfill(json={
            'connected': True, 'seen_at': 0, 'playing': None, 'last_end': None}))
        page.route('**/bridge/status', lambda route: route.fulfill(json={
            'connected': True, 'now_playing': None, 'resumable_player': None}))
        page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
        _wait_for_song(music, videos[0])
        music.wait_for_function('window.fixture && window.__tcNowPoller')
        _sample(h, music)
        h.eventually(lambda: (h.bridge.now_playing or {}).get('output_ready') is True)
        h.eventually(lambda: h.app.state.ctx.radio.session.position == 0)
        page.clock.run_for(32000)
        # The pending HTTP response may arrive after the clock advance. Let
        # its next poll run so the elapsed startup deadline can be observed.
        page.clock.resume()
        page.wait_for_function('window.playbackController.state()?.failed === true')
        # The backend has the actual native observation even while this app
        # document misses it; its saved occurrence must reflect that output.
        assert h.app.state.ctx.radio.session.position == 0
        if recovery == 'stream-play':
            song = page.locator('.radio-proposed-track').first
            try:
                song.wait_for(state='visible', timeout=15000)
            except PlaywrightTimeoutError:
                pytest.fail(str({'radio': h.app.state.ctx.radio.status(),
                                 'browser': page.evaluate('''() => ({
                                    url: location.href,
                                    title: document.title,
                                    body: document.body.innerText.slice(0, 500),
                                    state: window.playbackController?.state(),
                                    radio: document.querySelector('.radio-home')
                                        ? Alpine.$data(document.querySelector('.radio-home'))?.state : null,
                                 })''')}))
            target = song.get_attribute('data-video-id')
            with page.expect_response('**/radio/select') as selection:
                song.locator('.radio-proposed-art').click()
            assert selection.value.json()['ok']
            page.unroute('**/bridge/track-end')
            page.unroute('**/bridge/status')
            _wait_for_song(music, target)
            page.wait_for_function('''target => {
                const state = window.playbackController.state();
                return state?.entry.videoId === target && !state.paused && !state.starting && !state.failed;
            }''', arg=target, timeout=15000)
            _sample(h, music)
            h.eventually(lambda: (h.bridge.now_playing or {}).get('video_id') == target)
            assert h.bridge.now_playing['output_ready'] and h.bridge.now_playing['paused'] is False
            assert h.app.state.ctx.radio.session.position >= 0
            return
        page.unroute('**/bridge/track-end')
        page.unroute('**/bridge/status')
        monkeypatch.setattr(h.bridge, 'track_ended', lambda video, _: dropped.append(video))
        music.evaluate('''async () => {
            const video = document.querySelector('video');
            video.loop = false;
            video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
            await video.play();
        }''')
        music.wait_for_function("document.querySelector('video').currentTime > .05")
        _sample(h, music)
        music.locator('video').evaluate('video => { video.currentTime = 29.5; }')
        h.eventually(lambda: (h.bridge.now_playing or {}).get('ended') is True)
        try:
            _wait_for_song(music, videos[1])
        except PlaywrightTimeoutError:
            pytest.fail(str({'state': page.evaluate('window.playbackController.state()'),
                             'radio': h.app.state.ctx.radio.status(),
                             'remote': h.bridge.now_playing, 'url': music.url,
                             'saved': h.store.playlists.device_playlist(started['local_id'])}))
        page.wait_for_function('''() => {
            const state = window.playbackController.state();
            return state?.index === 1 && !state.paused && !state.starting && !state.failed;
        }''', timeout=15000)
        _sample(h, music)
        h.eventually(lambda: h.app.state.ctx.radio.session.position == 1)
        assert h.bridge.now_playing['video_id'] == videos[1]
        assert h.bridge.now_playing['output_ready'] and h.bridge.now_playing['paused'] is False
        assert videos[0] in dropped
    finally:
        music.close()
        page.close()


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('restart_backend', [False, True], ids=['same-backend', 'restarted-backend'])
def test_radio_episode_continues_off_page_after_substituted_native_end(
        installed_bridge, monkeypatch, restart_backend):
    """The off-page extension poll must advance the saved Radio episode, not just a browser queue."""
    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.library.music_api_composition import music_api

    h = installed_bridge
    _use_playlist_mirror(h)
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    videos = [f'offpage{index:04d}' for index in range(4)]
    alternates = {video: f'altpage{index:04d}' for index, video in enumerate(videos)}
    for index, video in enumerate(videos):
        h.store.tracks.upsert_track(video, f'Off-page song {index}', f'Artist {index}', duration_s=30)
    tracks = h.store.radio_catalog.details(videos)
    playlist = music_api(h.app.state.ctx).create_playlist(CreateMusicPlaylist(
        name='On Air off-page transition',
        tracks=[TrackSelection(track_id=tracks[video]['recording_id']) for video in videos]))
    started = h.app.state.ctx.radio.start(playlist_id=playlist['playlist_id'])

    page = h.context.new_page()
    page.goto(base + '/artists')
    music = _music(h, '?playing=true&v=prior')

    def substitute_video(route):
        url = urlsplit(route.request.url)
        query = parse_qs(url.query)
        alternate = alternates.get(query.get('v', [None])[0])
        if alternate:
            query['v'] = [alternate]
            route.fulfill(status=302, headers={
                'Location': urlunsplit(url._replace(query=urlencode(query, doseq=True))),
            })
        else:
            route.continue_()

    music.route('https://music.youtube.com/watch?*', substitute_video)
    dropped = []
    try:
        for tab in h.context.pages:
            if tab != page and tab.url.startswith(base):
                tab.close()
        page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
        for index in range(2):
            _wait_for_song(music, alternates[videos[index]])
            music.wait_for_function('window.fixture && window.__tcNowPoller')
            _sample(h, music)
            page.wait_for_function('''index => {
                const state = window.playbackController.state();
                return state?.index === index && !state.paused && !state.starting;
            }''', arg=index, timeout=15000)
            h.eventually(lambda: h.app.state.ctx.radio.session.position == index)
            if index == 1:
                if restart_backend:
                    h.restart_backend()
                    _use_playlist_mirror(h)
                    h.eventually(lambda: h.app.state.ctx.radio.session is not None and
                                 h.app.state.ctx.radio.session.episode_id == started['episode_id'])
                monkeypatch.setattr(h.bridge, 'track_ended', lambda video, _: dropped.append(video))
                page.route('**/bridge/status', lambda route: route.fulfill(json={'connected': False}))
                page.goto(base + '/taste')
                assert page.evaluate('window.playbackController.state().entry.radio.episode_id') == started['episode_id']
            music.evaluate('''async () => {
                const video = document.querySelector('video');
                video.loop = false;
                video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
                await video.play();
            }''')
            music.wait_for_function("document.querySelector('video').currentTime > .05")
            _sample(h, music)
            music.locator('video').evaluate('video => { video.currentTime = 29.5; }')
            if index == 1:
                h.eventually(lambda: (h.bridge.now_playing or {}).get('ended') is True)
                page.unroute('**/bridge/status')
            _wait_for_song(music, alternates[videos[index + 1]], timeout=25000)
            page.wait_for_function('''index => {
                const state = window.playbackController.state();
                return state?.index === index && !state.paused && !state.starting && !state.failed;
            }''', arg=index + 1, timeout=15000)
            h.eventually(lambda: h.app.state.ctx.radio.session.position == index + 1)
            assert page.evaluate('window.playbackController.state().entry.occurrenceId') == started['entries'][index + 1]['occurrenceId']
            assert h.app.state.ctx.radio.session.episode_id == started['episode_id']
        assert alternates[videos[1]] in dropped
        assert h.bridge.now_playing['video_id'] == alternates[videos[2]]
        assert h.bridge.now_playing['output_ready']
    finally:
        music.close()
        page.close()
