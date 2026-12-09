"""Song handoffs must not mistake the player's own pause for listener intent."""

import io
import json
import wave
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from yt_playlist.library.local_music import file_revision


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


def _wav_bytes(duration_s=2):
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as audio:
        audio.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\x00\x01' * (8000 * duration_s))
    return buf.getvalue()


def _local_snapshot(folder, count=4, *, duration_s=4, prefix='restart-local'):
    folder.mkdir(parents=True, exist_ok=True)
    payload = _wav_bytes(duration_s)
    files = {}
    for index in range(count):
        path = folder / f'{prefix}-{index}.wav'
        path.write_bytes(payload)
        files[f'{prefix}-{index}'] = {
            'root': str(folder), 'file': path.name, 'revision': file_revision(path.stat()),
            'duration': duration_s, 'title': f'Restart song {index}', 'artist': f'Artist {index}',
            'album': 'Restart album', 'tagged': True, 'audio_digest': f'{prefix}-{index}',
            'artwork_stream': None,
        }
    return {'folders': {str(folder): {'identity': file_revision(folder.stat())[:2]}}, 'files': files}


@pytest.mark.parametrize('bridge_bootstrap', ['full_app'])
@pytest.mark.parametrize('reload_page,slow_reply,end_before_join', [
    (True, True, True),
], ids=['reloaded-timeout-end-during-rejoin'])
def test_native_radio_ends_after_backend_restart_while_planning_is_blocked(
        request, slow_reply, end_before_join, reload_page, bridge_bootstrap, pytestconfig):
    from tests.browser_deadline import supervise_journey

    # Keep the real backend restart and actual media endings inside an owned
    # process group. A blocked server must not strand pytest teardown.
    report = Path('build/on-air-backend-restart-reports') / request.node.name
    if not supervise_journey(request, 'chromium', report, seconds=110):
        return
    _radio_ends_after_backend_restart_while_planning_is_blocked(
        request.getfixturevalue('installed_bridge'), request.getfixturevalue('monkeypatch'),
        request.getfixturevalue('tmp_path'), slow_reply, end_before_join, reload_page, pytestconfig)


def _radio_ends_after_backend_restart_while_planning_is_blocked(
        installed_bridge, monkeypatch, tmp_path, slow_reply, end_before_join, reload_page, pytestconfig):
    import threading
    import time

    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.composition.music_api_composition import music_api

    h = installed_bridge
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    saved_audio = _local_snapshot(tmp_path / 'restart-audio', count=4, duration_s=30)
    h.app.state.local_music._publish(saved_audio)
    rows = sorted(
        (row for row in h.store.radio_catalog.starter_library_tracks(600) if row.get('local_id')),
        key=lambda row: row['local_id'],
    )
    assert len(rows) == 4
    playlist = music_api(h.app.state.ctx).create_playlist(CreateMusicPlaylist(
        name='On Air restart queue',
        tracks=[TrackSelection(track_id=row['recording_id']) for row in rows]))
    started = h.app.state.ctx.radio.start(playlist_id=playlist['playlist_id'])
    page = h.context.new_page()
    page.goto(base + '/artists')
    for tab in h.context.pages:
        if tab != page and tab.url.startswith(base):
            tab.close()
    page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
    page.wait_for_function('window.playbackController.state()?.paused === false', timeout=15000)
    page.wait_for_function('document.querySelector("audio") && !document.querySelector("audio").paused', timeout=15000)
    h.eventually(lambda: (
        h.app.state.ctx.radio.session.position == 0
        and not h.app.state.ctx.radio.session.directions_worker_active
        and h.app.state.ctx.radio.persistence.load() is not None
        and h.app.state.ctx.radio.persistence.load()['position'] == 0
    ), timeout=15)

    # Keep the browser and its playback owner alive while the backend loses all
    # in-memory session state and cold background planning is held.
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
        h.app.state.local_music._publish(saved_audio)
        radio = h.app.state.ctx.radio
        radio.prepare()
        if end_before_join:
            assert rejoin_loading.wait(10), 'the new backend did not begin rejoining On Air'
        else:
            h.eventually(lambda: radio.session is not None and radio.session.monitoring, timeout=15)
        if reload_page:
            page.reload()
            try:
                page.wait_for_function('''expected => {
                    const state = window.playbackController?.state();
                    return state?.entry?.radio?.episode_id === expected.episode &&
                        state.entry.occurrenceId === expected.occurrence &&
                        state.index === 0 && !state.failed;
                }''', arg={'episode': started['episode_id'],
                           'occurrence': started['entries'][0]['occurrenceId']})
            except PlaywrightTimeoutError:
                pytest.fail(str(page.evaluate('''() => ({
                    state: window.playbackController?.state(),
                    saved: localStorage.getItem('tuneconsole.playback.queue'),
                })''')))
            page.evaluate("() => { void window.playbackController.command('play'); }")
            page.wait_for_function('document.querySelector("audio") && !document.querySelector("audio").paused',
                                   timeout=15000)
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
                # Hold the first continuation request until its timeout triggers a retry.
                assert retry.wait(15), 'the browser did not retry the timed-out continuation'
            elif slow_reply and occurrence == started['entries'][0]['occurrenceId']:
                retry.set()
            result = transition(episode, occurrence, **kwargs)
            attempt.update(entries=[entry['occurrenceId'] for entry in result['entries']],
                           finished=time.monotonic())
            return result

        monkeypatch.setattr(radio, 'recording_transition', continuation)
        for index in range(2):
            page.wait_for_function('document.querySelector("audio")?.duration >= 1', timeout=15000)
            page.evaluate('''() => {
                const audio = document.querySelector('audio');
                audio.currentTime = Math.max(0, audio.duration - .08);
            }''')
            if end_before_join and index == 0:
                page.wait_for_function('document.querySelector("audio")?.ended === true', timeout=10000)
                rejoin_gate.set()
            page.wait_for_function('''expected => {
                const state = window.playbackController.state();
                const audio = document.querySelector('audio');
                return state?.index === expected.index && state.entry.occurrenceId === expected.occurrence
                    && !state.paused && !state.starting && !state.failed
                    && audio && !audio.paused;
            }''', arg={'index': index + 1, 'occurrence': started['entries'][index + 1]['occurrenceId']},
                timeout=25000)
            h.eventually(lambda: radio.session.position == index + 1)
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
        page.close()


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_native_radio_end_while_backend_is_offline_rejoins_saved_successor(installed_bridge, tmp_path):
    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.composition.music_api_composition import music_api

    h = installed_bridge
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    saved_audio = _local_snapshot(tmp_path / 'offline-audio', count=2, duration_s=30, prefix='offline-local')
    h.app.state.local_music._publish(saved_audio)
    rows = sorted(
        (row for row in h.store.radio_catalog.starter_library_tracks(600) if row.get('local_id')),
        key=lambda row: row['local_id'],
    )
    assert len(rows) == 2
    playlist = music_api(h.app.state.ctx).create_playlist(CreateMusicPlaylist(
        name='On Air offline completion',
        tracks=[TrackSelection(track_id=row['recording_id']) for row in rows]))
    started = h.app.state.ctx.radio.start(playlist_id=playlist['playlist_id'])
    page = h.context.new_page()
    page.goto(base + '/artists')
    try:
        for tab in h.context.pages:
            if tab != page and tab.url.startswith(base):
                tab.close()
        page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
        page.wait_for_function('window.playbackController.state()?.paused === false', timeout=15000)
        page.wait_for_function('document.querySelector("audio")?.duration >= 1', timeout=15000)
        h.eventually(lambda: h.app.state.ctx.radio.session.position == 0)

        def finish_offline():
            page.evaluate('''() => {
                const audio = document.querySelector('audio');
                audio.currentTime = Math.max(0, audio.duration - .08);
            }''')
            page.wait_for_function('document.querySelector("audio")?.ended === true', timeout=10000)

        h.restart_backend(while_offline=finish_offline)
        h.app.state.local_music._publish(saved_audio)
        page.wait_for_function('''expected => {
            const state = window.playbackController.state();
            const audio = document.querySelector('audio');
            return state?.index === 1 && state.entry.occurrenceId === expected
                && !state.paused && !state.starting && !state.failed
                && audio && !audio.paused;
        }''', arg=started['entries'][1]['occurrenceId'], timeout=25000)
        h.eventually(lambda: h.app.state.ctx.radio.session.position == 1)
        assert h.app.state.ctx.radio.session.episode_id == started['episode_id']
    finally:
        page.close()


@pytest.mark.parametrize('failure,recovery', [
    ('http-error', 'automatic'),
    ('rejected', 'paused-then-play'),
], ids=['http-error-automatic', 'rejected-paused-then-play'])
def test_on_air_retries_uncertain_continuation_until_saved_successor_plays(page, failure, recovery):
    remote = {'allow': False, 'attempts': 0}
    wav = _wav_bytes(2)
    entries = [{'source': 'local', 'localId': f'local-{index}',
                'mediaUrl': f'http://localhost:18773/local-audio/local-{index}',
                'title': f'Local song {index}', 'artist': 'Artist',
                'playlistId': 1, 'occurrenceId': index + 1, 'recordingId': index + 1,
                'radio': {'episode_id': 'current-radio'}} for index in range(2)]

    def respond(route):
        path = route.request.url.partition('http://localhost:18773')[2]
        if path == '/':
            route.fulfill(content_type='text/html', body='<title>On Air continuation</title>')
        elif path.startswith('/local-audio/'):
            route.fulfill(content_type='audio/wav', body=wav)
        elif path == '/bridge/track-end':
            route.fulfill(json={'connected': False, 'seen_at': 0, 'playing': None, 'last_end': None})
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
    page.wait_for_function('window.playbackController.state()?.paused === false', timeout=5000)
    page.wait_for_function('document.querySelector("audio")?.duration >= 1', timeout=5000)
    page.evaluate('''() => {
        const audio = document.querySelector('audio');
        audio.currentTime = Math.max(0, audio.duration - .05);
    }''')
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
        # A restored local queue intentionally pauses until the listener resumes
        # it; clicking Play immediately advances the saved pending continuation.
        page.evaluate("() => { void window.playbackController.command('play'); }")
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        return state?.entry.occurrenceId === 2 && !state.paused && !state.failed;
    }''', timeout=15000)
    assert remote['attempts'] >= (4 if failure == 'http-error' else 2)


@pytest.mark.parametrize('transition,pause_at', [
    ('end-event', None),
    ('next-button', 2),
], ids=['end-event', 'next-button-paused'])
def test_on_air_keeps_playing_across_consecutive_source_handoffs(page, transition, pause_at):
    remote = {'playing': None, 'sequence': 0, 'last_end': None, 'hold_takeover': False}
    stops, continuations, starts = [], [], []
    wav = _wav_bytes(2)
    entries = [
        ({'source': 'youtube', 'videoId': f'song-{index}', 'playlistId': 1,
          'occurrenceId': index + 1, 'recordingId': index + 1,
          'radio': {'episode_id': 'current-radio'}}
         if index % 2 == 0 else
         {'source': 'local', 'localId': f'local-{index}',
          'mediaUrl': f'http://localhost:18773/local-audio/local-{index}',
          'title': f'Local {index}', 'artist': 'Artist', 'playlistId': 1,
          'occurrenceId': index + 1, 'recordingId': index + 1,
          'radio': {'episode_id': 'current-radio'}})
        for index in range(5)
    ]

    def respond(route):
        path = route.request.url.partition('http://localhost:18773')[2]
        if path == '/':
            route.fulfill(content_type='text/html', body='<title>On Air transitions</title>')
        elif path.startswith('/local-audio/'):
            route.fulfill(content_type='audio/wav', body=wav)
        elif path == '/play':
            video = parse_qs(urlsplit(route.request.post_data_json['url']).query)['v'][0]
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
            following = entries[occurrence:occurrence + 2] if entries[occurrence]['source'] == 'youtube' else [entries[occurrence]]
            route.fulfill(json={'ok': True, 'entries': following})
        elif path.startswith('/playback/playlist/'):
            occurrence = int(path.split('/')[4].split('?')[0])
            route.fulfill(json={'entry': entries[occurrence - 1]})
        elif path == '/home/tv/takeover':
            if remote['hold_takeover']:
                remote['hold_takeover'] = False
                stops.append(route)
            else:
                route.fulfill(json={'ok': True})
        else:
            route.fulfill(json={'ok': True})

    page.route('http://localhost:18773/**', respond)
    page.goto('http://localhost:18773/')
    page.add_script_tag(content=CONTROLLER.read_text())
    # Pass the first two entries so the YouTube -> Local boundary monitor is active.
    page.evaluate('entries => { void window.playbackController.play(entries); }', entries[:2])
    page.wait_for_function('window.playbackController.state()?.paused === false')

    for index in range(4):
        current_entry = entries[index]
        if current_entry['source'] == 'youtube':
            if transition == 'pause-before-end':
                page.evaluate('''playing => window.playbackController.observeYouTube({connected: true,
                    now_playing: {...playing, ended: false, paused: true, output_ready: true,
                                  snapshot_age: 0}}, performance.now())''', remote['playing'])
            remote['hold_takeover'] = True
            with page.expect_request('**/home/tv/takeover'):
                if transition == 'end-event':
                    remote['last_end'] = {'video_id': current_entry['videoId'],
                                          'playback_id': remote['playing']['playback_id'],
                                          'sequence': index + 1}
                elif transition in ('end-heartbeat', 'pause-before-end'):
                    remote['playing'].update(ended=True, paused=True, output_ready=False)
                else:
                    page.evaluate("() => { void window.playbackController.command('next'); }")
            page.evaluate('''playing => window.playbackController.observeYouTube({connected: true,
                now_playing: {...playing, paused: true, snapshot_age: 0}}, performance.now())''', remote['playing'])
            if index == pause_at:
                page.evaluate("() => { void window.playbackController.command('pause'); }")
            stops.pop(0).fulfill(json={'ok': True})
            if index == pause_at:
                page.wait_for_function('''() => {
                    const state = window.playbackController.state();
                    return state && state.paused && state.pauseRequested;
                }''', timeout=5000)
                page.evaluate("() => { void window.playbackController.command('play'); }")
            page.wait_for_function('''index => {
                const state = window.playbackController.state();
                return state?.index === index && !state.starting && !state.paused;
            }''', arg=index + 1, timeout=5000)
        else:
            # Local -> YouTube: finish local audio (or skip) to cross back to YouTube.
            expected_video = entries[index + 1]['videoId']
            with page.expect_request('**/play'):
                if transition == 'next-button':
                    page.evaluate("() => { void window.playbackController.command('next'); }")
                else:
                    page.wait_for_function('document.querySelector("audio")?.duration >= 1', timeout=5000)
                    page.evaluate('''() => {
                        const audio = document.querySelector('audio');
                        audio.currentTime = Math.max(0, audio.duration - .05);
                    }''')
            page.wait_for_function('''expected => {
                const state = window.playbackController.state();
                return state?.index === expected.index && state.entry.source === 'youtube'
                    && state.entry.videoId === expected.videoId;
            }''', arg={'index': index + 1, 'videoId': expected_video}, timeout=5000)
            page.wait_for_function('''({index, playing}) => {
                window.playbackController.observeYouTube({connected: true,
                    now_playing: {...playing, paused: false, output_ready: true, snapshot_age: 0}},
                    performance.now());
                const state = window.playbackController.state();
                return state?.index === index && !state.starting && !state.paused;
            }''', arg={'index': index + 1, 'playing': remote['playing']}, timeout=5000)
        assert continuations == list(range(1, index + 2))


def test_native_start_of_an_alternate_video_requires_its_document_token(installed_bridge):
    h = installed_bridge
    token = '0123456789abcdef0123456789abcdef'
    music = _music(h, f'?v=alternate01&tcPlayback={token}')
    _sample(h, music)

    def send(target):
        return h.worker.evaluate('''async ({url, target}) => {
            const tab = (await chrome.tabs.query({})).find(tab => tab.url === url);
            return chrome.tabs.sendMessage(tab.id, target);
        }''', {'url': music.url, 'target': target})

    assert send({'type': 'ensure-playing', 'videoId': 'requested01'})['playing'] is False
    assert music.locator('video').evaluate('video => video.paused') is True
    assert send({'type': 'ensure-playing', 'videoId': 'requested01', 'playbackId': 'f' * 32})['playing'] is False
    assert music.locator('video').evaluate('video => video.paused') is True
    music.evaluate('''() => {
        fixture.videoId = 'unrelated01';
        fixture.setBar(); fixture.setRating(); fixture.setMedia(); fixture.sample();
    }''')
    _sample(h, music)
    assert send({'type': 'ensure-playing', 'videoId': 'requested01', 'playbackId': token})['playing'] is False
    assert music.locator('video').evaluate('video => video.paused') is True
    music.evaluate('''() => {
        fixture.videoId = 'alternate01';
        fixture.setBar(); fixture.setRating(); fixture.setMedia(); fixture.sample();
    }''')
    _sample(h, music)
    reply = send({'type': 'ensure-playing', 'videoId': 'requested01', 'playbackId': token})
    assert reply['playing'] is True
    assert music.locator('video').evaluate('video => video.paused') is False
    assert reply['videoId'] == 'alternate01' and reply['playbackId'] == token
    music.close()
