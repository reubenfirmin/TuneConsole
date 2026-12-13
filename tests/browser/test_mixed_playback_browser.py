"""Exercise the mixed queue with real browser media and controlled sources."""

from tests.browser.playback_socket import mock_playback
from functools import lru_cache
from io import BytesIO
import json
from pathlib import Path
import re
import socket
from threading import Event
from time import monotonic, time
from urllib.parse import urljoin
import wave

import pytest
import uvicorn
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from tests.live_server import LiveServer
from tests.metadata_provenance_support import provider_result
from yt_playlist.integrations.acoustid import FingerprintMatch
from yt_playlist.composition import mode_composition
from yt_playlist.library import local_identification, local_audio_files, local_music
from yt_playlist.providers import acoustid, coverart, musicbrainz
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser
PLAYER_SCRIPT = Path(__file__).parents[2] / 'src/yt_playlist/web/static/playback-controller.js'


@lru_cache(maxsize=16)
def audio_fixture(seconds, *, silent=False):
    out = BytesIO()
    with wave.open(out, 'wb') as sound:
        sound.setparams((1, 1, 8000, 0, 'NONE', ''))
        samples = bytes([128] * 8) if silent else bytes([144, 136, 128, 120, 112, 120, 128, 136])
        sound.writeframes(samples * int(seconds * 1000))
    return out.getvalue()


@pytest.mark.parametrize('feature', ['radio'])
def test_existing_music_features_play_unmatched_local_audio(store, tmp_path, monkeypatch, page, pytestconfig, feature):
    from tests.home_fixture_support import returning_listener
    from yt_playlist.rec import mode_rules as mode_surfaces
    from yt_playlist.repos import recording_selection

    music = tmp_path / 'music'
    music.mkdir()
    for index in range(8):
        (music / f'Song {index}.wav').write_bytes(audio_fixture(60 + index, silent=True))
    read_tags = local_audio_files.read_audio_tags

    def tagged_audio(root, row, probe):
        tags = read_tags(root, row, probe)
        return {**tags, 'artist': Path(row['file']).stem.replace('Song', 'Artist'), 'album': 'Local album'}

    monkeypatch.setattr(local_audio_files, 'read_audio_tags', tagged_audio)
    if feature == 'radio':
        store.settings.set_setting('onboard_listening_format', 'radio')
    # Exercise an already reached listening feature. Fresh-user First sounds and
    # progression are covered separately, using the same recording catalog.
    returning_listener(store, 'radio' if feature == 'radio' else 'mixes', now=2000)
    app = create_app(store, dict, background_work=False, now_fn=lambda: 2200)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, port=port, log_level='warning'))
        with LiveServer(server, sockets=[sock]):
            base = f'http://127.0.0.1:{port}'
            page.goto(f'{base}/setup?tab=local-music')
            page.get_by_label('Music folder', exact=True).fill(str(music))
            page.get_by_role('button', name='Scan folder').click()
            expect(page.get_by_role('tabpanel', name='Local music').get_by_role('status')).to_have_text('Folder scanned.')
            recording_selection.prepare(store)
            if feature == 'radio':
                page.goto(f'{base}/?panel=radio')
                expect(page.locator('.radio-seed-start').first).to_be_visible()
                starts = []
                page.route('**/radio/start', lambda route: starts.append(route))
                with page.expect_request('**/radio/start'):
                    page.locator('.radio-seed-start').first.click(position={'x': 32, 'y': 32})
                page.wait_for_function('''() => [...document.querySelectorAll('audio')].some(
                    audio => !audio.paused && audio.currentTime > 0 && audio.currentSrc.includes('/local-audio/'))''')
                before_save = page.evaluate('window.playbackController.state()')
                first = before_save['entry']
                assert first['source'] == 'local' and not before_save['starting'] and not before_save['paused']
                assert not app.state.ctx.radio.status()['active']
                assert len(starts) == 1
                assert starts[0].request.post_data_json['recording_key'] == first['recordingKey']
                assert starts[0].request.post_data_json['seed_playback_id']
                page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'ordinary-recording-radio-before-session-save.png')
                with page.expect_response('**/radio/start') as response:
                    starts[0].continue_()
                started = response.value.json()
                assert started.get('ok') and started['app_owned'], started
                assert started['entries'][0]['recordingId'] == first['recordingId']
                expect(page.locator('.radio-session')).to_be_visible(timeout=5000)
                # Audio confirmation admits the session and its forward window.
                # Planning must preserve the seed already sounding, not replay it.
                deadline = monotonic() + 10
                while monotonic() < deadline:
                    session = app.state.ctx.radio.session
                    if (session.position == 0 and session.directions and not session.directions.filling
                            and not session.directions_worker_active
                            and any(branch and branch['tracks'] for branch in session.directions.slots)):
                        break
                    page.wait_for_timeout(25)
                else:
                    pytest.fail('The audible local seed did not finish preparing its streams')
                prepared = page.request.get(f'{base}/radio/status').json()
                assert prepared['position'] == 0 and any(branch['tracks'] for branch in prepared['directions'])
                assert not any(branch.get('filling') for branch in prepared['directions'])
                expect(page.locator('.radio-proposed-track').first).to_be_visible()
                assert app.state.ctx.radio.session.heard[0]['key'] == first['recordingKey']
                initial_queue = store.playlists.device_playlist(started['local_id'])['entries']
                assert len(initial_queue) == 3 and initial_queue[0]['recording_id'] == first['recordingId']
                assert len({entry['recording_id'] for entry in initial_queue}) == 3
                page.wait_for_function('''() => {
                    const state = window.playbackController.state();
                    return state?.entry.radio && !state.paused && !state.starting;
                }''')
                after_save = page.evaluate('window.playbackController.state()')
                assert after_save['entry']['recordingId'] == first['recordingId']
                assert after_save['position'] >= before_save['position']
                playing = page.request.get(f'{base}/radio/status').json()
                assert (playing['menu_id'], playing['revision']) == (prepared['menu_id'], prepared['revision'])
                assert store.playlists.device_playlist(started['local_id'])['entries'] == initial_queue
                expect(page.locator('.radio-proposed-track').first).to_be_visible(timeout=10000)
                expect(page.get_by_role('link', name='Get the extension', exact=True)).to_have_count(0)
                heard_at = page.locator('audio').evaluate('audio => audio.currentTime')
                page.get_by_role('tab', name='Mix tapes', exact=True).click()
                page.wait_for_function('''previous => [...document.querySelectorAll('audio')].some(
                    audio => !audio.paused && audio.currentTime > previous + .2)''', arg=heard_at)
                page.get_by_role('tab', name='On air', exact=True).click()
                expect(page.locator('.radio-proposed-track').first).to_be_visible()
                page.locator('audio').evaluate('audio => { audio.currentTime = audio.duration - .1; }')
                page.wait_for_function('id => window.playbackController.state()?.entry.recordingId !== id',
                                       arg=first['recordingId'])
                page.wait_for_function('''() => [...document.querySelectorAll('audio')].some(
                    audio => !audio.paused && audio.currentTime > 0)''')
                deadline = monotonic() + 10
                while monotonic() < deadline:
                    queue = store.playlists.device_playlist(started['local_id'])['entries']
                    if app.state.ctx.radio.session.position == 1 and len(queue) >= 4:
                        break
                    page.wait_for_timeout(25)
                else:
                    pytest.fail('The confirmed second song did not replenish its saved successors')
                assert len(queue) == 4 and queue[:3] == initial_queue
                assert len({entry['recording_id'] for entry in queue}) == 4
                page.wait_for_function('''() => document.querySelectorAll('.radio-history tr').length === 2''')
                history_play = page.locator('.radio-history .pl-play').first
                expect(history_play).to_have_attribute('data-radio-position', '0')
                with page.expect_response(lambda result: result.url.endswith('/radio/resume')):
                    history_play.click()
                page.wait_for_function('id => window.playbackController.state()?.entry.recordingId === id',
                                       arg=first['recordingId'])
                page.wait_for_function('''() => {
                    const playback = window.playbackController.state();
                    return playback && !playback.starting && !playback.paused;
                }''')
                expect(page.locator('.radio-history tr.radio-playing')).to_have_count(1)
                expect(page.locator('.radio-history tr.radio-playing')).to_have_attribute(
                    'data-recording-id', str(first['recordingId']))
                expect(page.locator('.radio-history tr.now-playing')).to_have_count(0)
                assert page.evaluate('window.playbackController.state().entry.radio.episode_id') == started['episode_id']
                page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'ordinary-recording-radio.png')
                assert len(page.context.pages) == 1 and not store.accounts.get_accounts()
                return
            assert mode_composition.scheduled(store, 2200) is not None
            page.goto(f'{base}/?panel=directions')
            card = page.locator('#gen-explore')
            selected = card.locator('[data-tracks]').evaluate('card => JSON.parse(card.dataset.tracks)')
            assert len(selected) >= 4 and all(track['local_id'].startswith('local-') for track in selected)
            selected_count = len(selected)
            expect(card.locator('.gen-focus')).not_to_be_visible()
            card.hover()
            page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'ordinary-mix-before-playback.png')
            saves = []
            page.route('**/home/generate', lambda route: saves.append(route))
            with page.expect_request('**/home/generate'):
                card.get_by_role('button', name='Save and play this mix', exact=True).click()
            page.wait_for_function('''() => [...document.querySelectorAll('audio')].some(
                audio => !audio.paused && audio.currentTime > .1 && audio.currentSrc.includes('/local-audio/'))''')
            before_save = page.evaluate('window.playbackController.state()')
            assert before_save['entry']['recordingId'] == selected[0]['recording_id']
            assert not before_save['entry'].get('playlistId')
            assert len(saves) == 1
            with page.expect_response(lambda result: result.url.endswith('/home/generate')) as saved:
                saves[0].continue_()
            receipt = saved.value
            assert receipt.headers.get('x-mix-playback') == '1', receipt.text()
            device = receipt.json()
            assert len(device['entries']) == selected_count
            assert all(entry['source'] == 'local' and entry['generated'] for entry in device['entries'])
            page.wait_for_url(base + device['playlist_url'])
            after_save = page.evaluate('window.playbackController.state()')
            assert after_save['entry']['recordingId'] == before_save['entry']['recordingId']
            assert after_save['position'] >= before_save['position']
            expect(page.locator('#playlist-track-body > tr')).to_have_count(selected_count)
            expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute(
                'data-occurrence', str(device['entries'][0]['occurrenceId']))
            page.wait_for_function('''() => [...document.querySelectorAll('audio')].some(
                audio => !audio.paused && audio.currentTime > 0 && audio.currentSrc.includes('/local-audio/'))''')
            dock = page.locator('.global-now-playing')
            expect(dock.get_by_role('button', name='Like', exact=True)).to_be_visible()
            recording = page.evaluate('window.playbackController.state().entry.recordingId')
            def _wait_rating(expected_status):
                deadline = monotonic() + 5
                while monotonic() < deadline:
                    if page.evaluate(
                        '''async id => (await (await fetch(`/track/recording/${id}/rating`)).json()).status''',
                        recording,
                    ) == expected_status:
                        return
                    page.wait_for_timeout(20)
                raise AssertionError(f'Rating for {recording} did not reach {expected_status}')

            dock.get_by_role('button', name='Like', exact=True).click()
            expect(dock.get_by_role('button', name='Like', exact=True)).to_have_attribute('aria-pressed', 'true')
            _wait_rating('LIKE')
            seek = dock.get_by_role('slider', name='Seek track')
            seek.evaluate('(input) => { input.value = 20; input.dispatchEvent(new Event("change", {bubbles:true})); }')
            page.wait_for_function('''() => [...document.querySelectorAll('audio')].some(
                audio => !audio.paused && audio.currentTime >= 20)''')
            page.screenshot(path=str(Path(pytestconfig.getoption('--output')) / 'ordinary-track-playback.png'))
            dock.get_by_role('button', name='Dislike and skip').click()
            page.wait_for_function('id => window.playbackController.state()?.entry.recordingId !== id', arg=recording)
            _wait_rating('DISLIKE')
            assert len(page.context.pages) == 1 and not store.accounts.get_accounts()


def test_playlist_radio_replacement_preserves_interrupted_audible_play(store, tmp_path, monkeypatch, page):
    from tests.home_fixture_support import returning_listener
    from yt_playlist.repos import recording_selection

    music = tmp_path / 'music'
    music.mkdir()
    for index in range(8):
        (music / f'Song {index}.wav').write_bytes(audio_fixture(60, silent=True))
    read_tags = local_audio_files.read_audio_tags

    def tagged_audio(root, row, probe):
        tags = read_tags(root, row, probe)
        return {**tags, 'artist': Path(row['file']).stem.replace('Song', 'Artist'), 'album': 'Local album'}

    monkeypatch.setattr(local_audio_files, 'read_audio_tags', tagged_audio)
    store.settings.set_setting('onboard_listening_format', 'radio')
    returning_listener(store, 'radio')
    app = create_app(store, dict, background_work=False, now_fn=time)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, port=port, log_level='warning'))
        with LiveServer(server, sockets=[sock]):
            base = f'http://127.0.0.1:{port}'
            page.goto(f'{base}/setup?tab=local-music')
            page.get_by_label('Music folder', exact=True).fill(str(music))
            page.get_by_role('button', name='Scan folder').click()
            expect(page.get_by_role('tabpanel', name='Local music').get_by_role('status')).to_have_text('Folder scanned.')
            recording_selection.prepare(store)

            rows = store.conn.execute(
                "SELECT id AS source_id, recording_id FROM track_sources WHERE source_type='local' ORDER BY id"
            ).fetchall()
            assert len(rows) >= 8
            members = [(row['source_id'], row['recording_id'], None, None, None) for row in rows[:8]]
            first_playlist = store.playlists.create_device_playlist('Set One', members[:4])
            second_playlist = store.playlists.create_device_playlist('Set Two', members[4:8])

            page.set_viewport_size({'width': 1440, 'height': 1000})
            page.goto(f'{base}/?panel=radio')
            page.wait_for_function('window.playbackController !== undefined')
            first_start = page.request.post(
                f'{base}/api/music/radio/start', data={'playlist_id': first_playlist}).json()
            assert first_start.get('status') in ('playing', 'dispatched'), first_start
            page.wait_for_function('''() => {
                const state = window.playbackController.state();
                return state?.entry?.radio?.episode_id && !state.paused && !state.starting
                    && [...document.querySelectorAll('audio')].some(a => !a.paused && a.currentTime > .25);
            }''')
            first_state = page.evaluate('window.playbackController.state()')
            first_episode = first_state['entry']['radio']['episode_id']
            first_occurrence = first_state['entry']['occurrenceId']

            page.locator('.global-now-playing').get_by_role('button', name='Next / skip', exact=True).click()
            page.wait_for_function('''prev => {
                const state = window.playbackController.state();
                return state?.entry?.occurrenceId && state.entry.occurrenceId !== prev
                    && !state.paused && !state.starting
                    && [...document.querySelectorAll('audio')].some(a => !a.paused && a.currentTime > .25);
            }''', arg=first_occurrence)
            second_occurrence = page.evaluate('window.playbackController.state().entry.occurrenceId')

            page.goto(f'{base}/playlist/{second_playlist}')
            expect(page.get_by_role('heading', name='Set Two', exact=True)).to_be_visible()
            page.wait_for_function('window.playbackController !== undefined')
            with page.expect_response('**/radio/stop'):
                second_start = page.request.post(
                    f'{base}/api/music/radio/start', data={'playlist_id': second_playlist}).json()
            assert second_start.get('status') in ('playing', 'dispatched'), second_start
            page.wait_for_function('''prevEpisode => {
                const state = window.playbackController.state();
                return state?.entry?.radio?.episode_id && state.entry.radio.episode_id !== prevEpisode
                    && !state.paused && !state.starting;
            }''', arg=first_episode)
            assert app.state.ctx.radio.work.wait(10)

            archived = store.radio_checkpoints.journal(first_episode)
            assert archived and archived['archived'] and not archived['partial']
            plays = [event for event in archived['journal'] if event['kind'] == 'play']
            assert [play['occurrence'] for play in plays] == [first_occurrence, second_occurrence]
            assert [play['exit'] for play in plays] == ['skip', 'interrupted']
            assert all(play['audible_s'] and play['audible_s'] > 0 for play in plays), plays



def fixture_acoustid(monkeypatch, recordings_by_duration):
    monkeypatch.setattr(local_identification, 'fingerprint', lambda *_: 'fixture-fingerprint')
    monkeypatch.setattr(acoustid, 'lookup', lambda _, duration, **__: [
        FingerprintMatch(recordings_by_duration[duration], 'controlled', .99, duration=duration),
    ] if duration in recordings_by_duration else [])


def connect_acoustid(page, base=None):
    target = urljoin(base or page.url, '/settings/acoustid-key')
    response = page.request.post(target, form={'key': 'fixture'})
    assert response.status == 204


def scan_folder(page, base, music):
    response = page.request.post(
        f'{base}/setup/local-music',
        form={'folder': str(music)},
        headers={'HX-Request': 'true'},
    )
    assert response.ok
    deadline = monotonic() + 10
    while monotonic() < deadline:
        status = page.request.get(f'{base}/setup/local-music')
        if 'Folder scanned.' in status.text():
            return
        page.wait_for_timeout(15)
    pytest.fail('Local folder scan did not complete')


@pytest.mark.parametrize('sources', [
    ('local', 'youtube', 'local'),
])
def test_mixed_queue_waits_for_one_audio_owner_at_each_boundary(page, sources):
    audio = audio_fixture(0.5)

    def response(route):
        if route.request.url.endswith('/radio/status'):
            route.fulfill(json={'active': False})
        elif route.request.url.endswith('.wav'):
            route.fulfill(content_type='audio/wav', body=audio)
        else:
            route.fulfill(content_type='text/html', body='''
                <button id="play">Play</button>
                <main></main>
                <audio id="local"></audio><audio id="youtube"></audio>
            ''')

    page.route('https://mixed.test/**', response)
    page.goto('https://mixed.test/')
    page.add_script_tag(path=PLAYER_SCRIPT)
    page.evaluate('''sources => {
        const media = [...document.querySelectorAll('audio')];
        const events = window.recorded = [];
        const sourcesById = Object.fromEntries(media.map(audio => {
            audio.addEventListener('playing', () => events.push({
                source: audio.id, active: media.filter(item => !item.paused && !item.ended).length,
            }));
            return [audio.id, {
                async start(entry, ended) {
                    audio.src = entry.mediaUrl;
                    audio.addEventListener('ended', () => { ended(); ended(); }, {once: true});
                    await audio.play();
                },
                stop() {
                    audio.pause();
                    audio.removeAttribute('src');
                    audio.load();
                },
            }];
        }));
        const queue = new window.playbackController.constructor({...sourcesById, report(state) {
            window.lastPlayback = state;
        }});
        document.getElementById('play').onclick = () => queue.play(sources.map((source, index) => ({
            source, mediaUrl: '/track-' + index + '.wav',
        })));
    }''', sources)
    page.get_by_role('button', name='Play').click()
    page.wait_for_function('window.lastPlayback?.index === 0')
    page.evaluate("document.querySelector('main').outerHTML = '<main>Another page</main>'")
    page.wait_for_function('window.recorded.length === 3 && window.lastPlayback?.entry === undefined')
    assert page.evaluate('window.recorded') == [{'source': source, 'active': 1} for source in sources]


@pytest.mark.parametrize('source,handoff', [('local', 'play'), ('youtube', 'end')])
def test_missing_playlist_sources_keep_the_failed_occurrence_until_retry_or_next(page, source, handoff):
    requested = []
    missing = 1 if handoff == 'play' else 2

    def respond(route):
        path = route.request.url.partition('https://missing-source.test')[2]
        if path == '/radio/status':
            route.fulfill(json={'active': False})
        elif path.startswith('/playback/playlist/1/'):
            occurrence = int(path.split('/')[4].split('?')[0])
            requested.append(occurrence)
            entry = None if occurrence in (missing, missing + 1) else {
                'source': source, 'mediaUrl': f'/local-audio/{occurrence}',
                'videoId': f'video-{occurrence}', 'playlistId': 1,
                'occurrenceId': occurrence, 'title': f'Recording {occurrence}',
            }
            route.fulfill(json={'entry': entry})
        else:
            route.fulfill(content_type='text/html', body='<button id="play">Play playlist</button>')

    page.route('https://missing-source.test/**', respond)
    page.goto('https://missing-source.test/')
    page.add_script_tag(path=PLAYER_SCRIPT)
    page.evaluate('''({source, count}) => {
        const adapter = {
            async start(entry, ended) { window.started.push(entry.occurrenceId); window.endSong = ended; },
            async stop() {}, async setPaused() {}, async pauseIfPlaying() {},
        };
        window.started = [];
        window.testController = new window.playbackController.constructor({
            local: adapter, youtube: adapter,
            report(state) { window.lastPlayback = state; },
        });
        document.querySelector('#play').onclick = () => window.testController.play(
            Array.from({length: count}, (_, index) => ({
                source, mediaUrl: '/local-audio/' + (index + 1), videoId: 'video-' + (index + 1),
                playlistId: 1, occurrenceId: index + 1, title: 'Recording ' + (index + 1),
            })));
    }''', {'source': source, 'count': missing + 2})
    page.get_by_role('button', name='Play playlist').click()
    if handoff == 'end':
        page.wait_for_function('window.started.length === 1 && !window.lastPlayback.starting')
        page.evaluate('window.endSong()')
    page.wait_for_function('window.lastPlayback?.failed && !window.lastPlayback.starting')
    assert requested == list(range(1, missing + 1))
    state = page.evaluate('window.testController.state()')
    assert state['entry']['occurrenceId'] == missing and state['index'] == missing - 1
    assert state['paused']
    assert page.evaluate('window.started') == ([1] if handoff == 'end' else [])

    # Retry checks the same occurrence; each explicit Next selects only one song.
    page.evaluate("window.testController.command('play')")
    assert requested == [*range(1, missing + 1), missing]
    page.evaluate("window.testController.command('next')")
    assert requested == [*range(1, missing + 1), missing, missing + 1]
    assert page.evaluate('window.testController.state().entry.occurrenceId') == missing + 1
    assert page.evaluate('window.testController.state().failed')
    page.evaluate("window.testController.command('next')")
    assert requested == [*range(1, missing + 1), missing, missing + 1, missing + 2]
    assert page.evaluate('window.testController.state().entry.occurrenceId') == missing + 2
    assert not page.evaluate('window.testController.state().paused')
    assert page.evaluate('window.started') == ([1, missing + 2] if handoff == 'end' else [missing + 2])


def test_local_listen_survives_a_temporary_backend_outage(page):
    audio = audio_fixture(1.5)
    submissions = []

    def respond(route):
        url = route.request.url
        if url.endswith('/radio/status'):
            route.fulfill(json={'active': False})
        elif url.endswith('/local-audio/fixture'):
            route.fulfill(content_type='audio/wav', body=audio)
        elif url.endswith('/playback/local-listen/fixture'):
            submissions.append(route.request.post_data_json)
            route.fulfill(status=503 if len(submissions) <= 3 else 204)
        else:
            route.fulfill(content_type='text/html', body='<button id="play">Play</button>')

    page.route('https://local-listen.test/**', respond)
    page.goto('https://local-listen.test/')
    page.add_script_tag(path=PLAYER_SCRIPT)
    page.evaluate('''() => {
        window.testController = new window.playbackController.constructor({
            youtube: {pauseIfPlaying() {}},
        });
        window.addEventListener('playback-state', event => { window.playbackError = event.detail.error?.message; });
        document.querySelector('#play').onclick = () => window.testController.play([{
            source: 'local', localId: 'fixture', mediaUrl: '/local-audio/fixture',
            recordingReference: 'recording', duration: 1.5,
        }, {
            source: 'local', localId: 'fixture', mediaUrl: '/local-audio/fixture', duration: 1.5,
        }]);
    }''')
    page.get_by_role('button', name='Play').click()
    page.wait_for_function('window.testController.state()?.entry?.source === "local" && window.testController.state()?.paused === false')
    page.wait_for_function('window.testController.state()?.index === 1', timeout=10000)
    page.wait_for_function('window.testController.state() === null', timeout=10000)
    page.wait_for_function('!Object.keys(localStorage).some(key => key.startsWith("tuneconsole.playback.listen."))', timeout=10000)
    state = page.evaluate('''() => ({state: window.testController.state(), error: window.playbackError, audio: [...document.querySelectorAll('audio')].map(a => ({paused: a.paused, ended: a.ended, time: a.currentTime, error: a.error?.code}))})''')
    assert len(submissions) > 3, f'A transient outage discarded the pending local listen: {state}'
    assert len({submission['capture'] for submission in submissions}) == 1
    assert not page.evaluate('Object.keys(localStorage).some(key => key.startsWith("tuneconsole.playback.listen."))')


def test_pending_local_listen_is_retried_after_browser_restart(page):
    audio = audio_fixture(1.5)
    submissions = []
    recovered = [False]

    def respond(route):
        if route.request.url.endswith('/radio/status'):
            route.fulfill(json={'active': False})
        elif route.request.url.endswith('/local-audio/fixture'):
            route.fulfill(content_type='audio/wav', body=audio)
        elif route.request.url.endswith('/playback/local-listen/fixture'):
            submissions.append(route.request.post_data_json)
            route.fulfill(status=204 if recovered[0] else 503)
        else:
            route.fulfill(content_type='text/html', body='<button id="play">Play</button>')

    page.route('https://local-listen.test/**', respond)
    page.goto('https://local-listen.test/')
    page.add_script_tag(path=PLAYER_SCRIPT)
    page.evaluate('''() => {
        window.testController = new window.playbackController.constructor({youtube: {pauseIfPlaying() {}}});
        document.querySelector('#play').onclick = () => window.testController.play([{
            source: 'local', localId: 'fixture', mediaUrl: '/local-audio/fixture',
            recordingReference: 'recording', duration: 1.5,
        }]);
    }''')
    page.get_by_role('button', name='Play').click()
    page.wait_for_function('window.testController.state()?.paused === false')
    page.wait_for_function('Object.keys(localStorage).some(key => key.startsWith("tuneconsole.playback.listen."))')
    for _ in range(50):
        if len(submissions) >= 3:
            break
        page.wait_for_timeout(100)
    assert len(submissions) >= 3
    capture = submissions[0]['capture']
    assert {submission['capture'] for submission in submissions} == {capture}

    page.reload()
    recovered[0] = True
    page.add_script_tag(path=PLAYER_SCRIPT)
    page.wait_for_function('!Object.keys(localStorage).some(key => key.startsWith("tuneconsole.playback.listen."))')
    assert submissions[-1]['capture'] == capture
    assert not page.locator('audio').count()  # Replaying evidence does not restart playback.


def test_local_listen_waits_for_source_recovery(page):
    audio = audio_fixture(1.5)
    submissions = []
    recovered = [False]

    def respond(route):
        if route.request.url.endswith('/radio/status'):
            route.fulfill(json={'active': False})
        elif route.request.url.endswith('/local-audio/fixture'):
            route.fulfill(content_type='audio/wav', body=audio)
        elif route.request.url.endswith('/playback/local-listen/fixture'):
            submissions.append(route.request.post_data_json)
            route.fulfill(status=204 if recovered[0] else 503)
        else:
            route.fulfill(content_type='text/html', body='<button id="play">Play</button>')

    page.route('https://local-listen.test/**', respond)
    page.goto('https://local-listen.test/')
    page.add_script_tag(path=PLAYER_SCRIPT)
    page.evaluate('''() => {
        window.testController = new window.playbackController.constructor({youtube: {pauseIfPlaying() {}}});
        document.querySelector('#play').onclick = () => window.testController.play([{
            source: 'local', localId: 'fixture', mediaUrl: '/local-audio/fixture',
            recordingReference: 'recording', duration: 1.5,
        }]);
    }''')
    page.get_by_role('button', name='Play').click()
    page.wait_for_function('window.testController.state()?.paused === false')
    page.wait_for_function('Object.keys(localStorage).some(key => key.startsWith("tuneconsole.playback.listen."))')
    page.wait_for_function('window.testController.state() === null', timeout=10000)
    assert submissions and all(submission['capture'] == submissions[0]['capture'] for submission in submissions)
    recovered[0] = True
    page.wait_for_function('!Object.keys(localStorage).some(key => key.startsWith("tuneconsole.playback.listen."))', timeout=10000)
    assert len(submissions) > 1, 'A temporary source outage discarded qualified listening evidence'


def test_local_listen_retains_an_older_capture_until_source_recovers(page):
    submissions = []
    recovered = [False]
    capture = '8749ea4f-85e0-49d4-9b8a-530fc5771e7c'

    def respond(route):
        if route.request.url.endswith('/playback/local-listen/fixture'):
            submissions.append(route.request.post_data_json)
            route.fulfill(status=204 if recovered[0] else 503)
        else:
            route.fulfill(content_type='text/html', body='<main></main>')

    page.clock.install()
    page.route('https://local-listen.test/**', respond)
    page.goto('https://local-listen.test/')
    page.evaluate('''capture => localStorage.setItem('tuneconsole.playback.listen.' + capture,
        JSON.stringify({mediaUrl: '/local-audio/fixture', conflictAt: Date.now() - 86400001,
            pending: {capture, recording: 'recording', audible: 2, generated: false,
                completed: false, timezone: 'America/Costa_Rica'}}))''', capture)
    with page.expect_response('**/playback/local-listen/fixture'):
        page.add_script_tag(path=PLAYER_SCRIPT)
    page.wait_for_function('window.playbackController !== undefined')
    for step in (400, 800):
        with page.expect_response('**/playback/local-listen/fixture'):
            page.clock.fast_forward(step)
    assert submissions and all(submission['capture'] == capture for submission in submissions)
    assert page.evaluate('Object.keys(localStorage).some(key => key.startsWith("tuneconsole.playback.listen."))')
    recovered[0] = True
    with page.expect_response('**/playback/local-listen/fixture'):
        page.clock.fast_forward(1000)
    page.wait_for_function('!Object.keys(localStorage).some(key => key.startsWith("tuneconsole.playback.listen."))', timeout=5000)
    assert len(submissions) > 1


def test_local_listen_discards_a_confirmed_invalid_capture(page):
    submissions = []
    capture = '8749ea4f-85e0-49d4-9b8a-530fc5771e7c'

    def respond(route):
        if route.request.url.endswith('/playback/local-listen/fixture'):
            submissions.append(route.request.post_data_json)
            route.fulfill(status=409)
        else:
            route.fulfill(content_type='text/html', body='<main></main>')

    page.route('https://local-listen.test/**', respond)
    page.goto('https://local-listen.test/')
    page.evaluate('''capture => localStorage.setItem('tuneconsole.playback.listen.' + capture,
        JSON.stringify({mediaUrl: '/local-audio/fixture', pending: {
            capture, recording: 'recording', audible: 2, generated: false,
            completed: false, timezone: 'America/Costa_Rica'}}))''', capture)
    page.add_script_tag(path=PLAYER_SCRIPT)
    page.wait_for_function('!Object.keys(localStorage).some(key => key.startsWith("tuneconsole.playback.listen."))')
    assert len(submissions) == 1
    assert submissions[0]['capture'] == capture


def test_pause_during_handoff_defers_the_next_source_until_play(page):
    page.route('http://localhost/', lambda route: route.fulfill(content_type='text/html', body='<main></main>'))
    page.route('http://localhost/radio/status', lambda route: route.fulfill(json={'active': False}))
    page.goto('http://localhost/')
    page.add_script_tag(path=PLAYER_SCRIPT)
    page.evaluate('''async () => {
        window.started = [];
        const stop = new Promise(resolve => { window.finishStop = resolve; });
        const local = {
            start(entry, ended) {
                started.push(entry.source);
                window.endLocal = ended;
            },
            stop() {
                window.stopping = true;
                return stop;
            },
        };
        const youtube = {
            start(entry) { started.push(entry.source); },
            stop() {},
        };
        window.queue = new window.playbackController.constructor({local, youtube});
        await queue.play([{source: 'local'}, {source: 'youtube'}]);
        window.endLocal();
    }''')
    page.wait_for_function('window.stopping')
    assert page.evaluate('''async () => {
        const pause = queue.command('pause');
        window.finishStop();
        await pause;
        return {started, state: queue.state()};
    }''') == {
        'started': ['local'],
        'state': {'index': 1, 'entry': {'source': 'youtube'}, 'paused': True,
                  'pauseRequested': True, 'starting': False, 'restored': False, 'failed': None, 'position': 0},
    }
    assert page.evaluate("async () => { await queue.command('play'); return started; }") == ['local', 'youtube']


def _wav_duration(root, row):
    with wave.open(str(root / row['file']), 'rb') as sound:
        return round(sound.getnframes() / sound.getframerate())


@pytest.fixture
def mixed_app(store, tmp_path, monkeypatch):
    music = tmp_path / 'music'
    nested = music / 'disc'
    music.mkdir()
    nested.mkdir()
    (nested / 'First local.wav').write_bytes(audio_fixture(3))
    (nested / 'Second local.wav').write_bytes(audio_fixture(2))
    ids = {duration: f'4068ba5d-9d37-4fed-880c-f4b9987274d{duration}' for duration in (2, 3)}
    read_tags = local_audio_files.read_audio_tags

    def tagged_fixture(root, row, probe):
        tags = read_tags(root, row, probe)
        duration = tags.get('duration') or _wav_duration(root, row)
        tags = {**tags, 'duration': duration}
        if duration == 3:
            return {**tags, 'title': 'First local', 'artist': 'Artist',
                    'album': 'Local release', 'recording_tag': ids[3]}
        return tags

    monkeypatch.setattr(local_audio_files, 'read_audio_tags', tagged_fixture)
    fixture_acoustid(monkeypatch, ids)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'length': 3000 if reference == ids[3] else 2000,
        'title': 'First local' if reference == ids[3] else 'Second local',
        'artist-credit': [{'name': 'Artist'}],
    })
    account = store.accounts.upsert_account('Main', None, True)
    playlist = store.playlists.upsert_playlist(account, 'PL-test-mixed', 'Test playlist', 2, 'hash', 1.0)
    store.playlists.set_playlist_tracks(playlist, [
        store.tracks.upsert_track('video-a', 'First YouTube', 'Artist', '', 1, 1),
        store.tracks.upsert_track('video-b', 'Second YouTube', 'Artist', '', 1, 1),
    ])
    app = create_app(store, dict, background_work=False)

    @app.middleware('http')
    async def _fast_local_polling(request, call_next):
        response = await call_next(request)
        if ((request.url.path.startswith('/library/local') or '/recording-review' in request.url.path)
                and 'text/html' in response.headers.get('content-type', '')):
            from starlette.responses import Response
            chunks = [chunk async for chunk in response.body_iterator]
            body = b''.join(chunks).replace(b'every 4s', b'every 150ms')
            headers = {k: v for k, v in response.headers.items() if k.lower() != 'content-length'}
            return Response(body, status_code=response.status_code, headers=headers, media_type=response.media_type)
        return response

    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, port=port, log_level='warning'))
        with LiveServer(server, sockets=[sock]):
            yield f'http://127.0.0.1:{port}', playlist, music


def open_local_tracks(page):
    toggle = page.get_by_role('button', name='Navigation menu', exact=True)
    if toggle.is_visible() and toggle.get_attribute('aria-expanded') != 'true':
        toggle.click()
    local = page.get_by_role('navigation').get_by_role('link', name='Local', exact=True)
    local.click()
    expect(page.locator('#local-library-link')).to_have_attribute('aria-current', 'page')
    expect(page.get_by_role('heading', name='Local music', exact=True)).to_be_visible()


@pytest.mark.parametrize('width', [1440])
def test_local_filename_format_controls_preview_and_persist(mixed_app, page, store, request, width):
    from yt_playlist.library import local_filename_formats
    from tests.browser.welcome_support import dismiss_welcome

    base, _, _ = mixed_app
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(base)
    dismiss_welcome(page)
    menu = page.get_by_role('button', name='Navigation menu', exact=True)
    if menu.is_visible() and menu.get_attribute('aria-expanded') != 'true':
        menu.click()
    navigation = page.locator('#app-navigation-menu')
    navigation.get_by_role('button', name='Tools', exact=True).click()
    expect(navigation.locator('.tools-pop')).to_have_css('opacity', '1')
    expect(navigation.get_by_role('link', name='Setup', exact=True)).to_be_in_viewport()
    output = Path(request.config.getoption('output'))
    page.screenshot(path=output / f'filename-formats-tools-{width}.png')
    navigation.get_by_role('link', name='Setup', exact=True).click()
    page.get_by_role('tab', name='Local music', exact=True).click()
    section = page.get_by_role('region', name='Filename formats')
    expect(section).to_be_visible()
    expect(section.get_by_text('Artist and title tags take precedence.', exact=False)).to_be_visible()
    for filename, artist, title, version in (
        ('U2 - One (Songs Of Surrender).mp3', 'U2', 'One', 'Songs Of Surrender'),
        ('Audiofly - Atacama [Mixed].mp3', 'Audiofly', 'Atacama', 'Mixed'),
        ('Audiofly - Atacama - Unmixed.mp3', 'Audiofly', 'Atacama', 'Unmixed'),
    ):
        section.get_by_label('Try a filename').fill(filename)
        section.get_by_role('button', name='Preview names').click()
        for value in (artist, title, version):
            expect(section.get_by_role('cell', name=value, exact=True)).to_be_visible()
    for checkbox in section.get_by_role('checkbox').all():
        checkbox.uncheck()
    section.get_by_label('Add a format', exact=True).fill('{track}. {artist} :: {title} ({version})')
    section.get_by_role('button', name='Add format', exact=True).click()
    section.get_by_label('Try a filename').fill('02. Sia :: Chandelier (Piano Version).mp3')
    section.get_by_role('button', name='Preview names').click()
    expect(section.get_by_role('cell', name='Sia', exact=True)).to_be_visible()
    expect(section.get_by_role('cell', name='Chandelier', exact=True)).to_be_visible()
    expect(section.get_by_role('columnheader', name='Version', exact=True)).to_be_visible()
    expect(section.get_by_role('cell', name='Piano Version', exact=True)).to_be_visible()
    section.scroll_into_view_if_needed()
    page.screenshot(path=Path(request.config.getoption('output')) / f'filename-version-preview-{width}.png', full_page=True)
    assert store.settings.get_setting(local_filename_formats.SETTING) is None
    section.get_by_role('button', name='Save formats').click()
    expect(section.get_by_role('status')).to_have_text('Filename formats saved.')
    page.reload()
    page.get_by_role('tab', name='Local music', exact=True).click()
    section = page.get_by_role('region', name='Filename formats')
    expect(section.get_by_role('checkbox', checked=True)).to_have_count(1)
    expect(section.get_by_role('checkbox', checked=True)).to_have_value('{track}. {artist} :: {title} ({version})')
    section.scroll_into_view_if_needed()
    page.screenshot(path=Path(request.config.getoption('output')) / f'filename-formats-{width}.png', full_page=True)


def wait_for_tagged_file(page):
    expect(page.get_by_role('table').get_by_role('link', name='First local', exact=True)).to_be_visible(timeout=10_000)


@pytest.mark.parametrize('width', [1440])
def test_local_tracks_use_playlist_columns_and_song_actions(mixed_app, page, request, width):
    base, _, music = mixed_app
    page.set_viewport_size({'width': width, 'height': 900})
    scan_folder(page, base, music)
    page.goto(f'{base}/library/local')
    wait_for_tagged_file(page)

    table = page.get_by_role('table', name='All local tracks')
    assert [label.strip() for label in table.locator('thead th').all_text_contents()] == [
        '#', '', '', 'Song', 'Artist', 'Album', 'Year', 'Genre', 'Folder', 'Plays', 'Length', '',
    ]
    row = table.locator('tbody tr').filter(has_text='First local').first
    alignment = table.evaluate('''table => {
      const headers = [...table.tHead.rows[0].cells];
      const cells = [...table.tBodies[0].rows[0].cells];
      return {
        headerBottom: table.tHead.getBoundingClientRect().bottom,
        rowTop: table.tBodies[0].rows[0].getBoundingClientRect().top,
        offsets: headers.map((header, index) =>
          Math.abs(header.getBoundingClientRect().left - cells[index].getBoundingClientRect().left)),
      };
    }''')
    assert alignment['headerBottom'] <= alignment['rowTop'] + 1, alignment
    assert max(alignment['offsets']) <= 2, alignment
    card = page.get_by_role('region', name='Track table')
    page.evaluate('document.fonts.ready')
    # Local page stays inside the standard centered main container, not full viewport-minus-rail width.
    main_box = page.locator('main.page-local-tracks').bounding_box()
    assert main_box is not None
    if width >= 1040:
        expected_main = min(1088, width - 432)
        assert abs(main_box['width'] - expected_main) <= 2, (width, main_box, expected_main)
        assert abs((main_box['x'] + main_box['width'] / 2) - width / 2) <= 2, (width, main_box)
    else:
        assert main_box['width'] <= 1088 + 1, (width, main_box)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert card.evaluate('element => element.scrollWidth <= element.clientWidth + 1')
    assert table.locator('tbody td').evaluate_all('''cells => cells.every(cell => {
      const bounds = cell.closest('.local-track-card').getBoundingClientRect();
      const rect = cell.getBoundingClientRect();
      return rect.left >= bounds.left && rect.right <= bounds.right + 1
        && cell.scrollWidth <= cell.clientWidth + 1;
    })''')
    assert table.locator('thead th').evaluate_all('''headers => headers.every(
      header => header.scrollWidth <= header.clientWidth + 1)''')
    assert row.locator('.local-track-folder .track-cell').evaluate('''cell => {
      const range = document.createRange();
      range.selectNodeContents(cell);
      return range.getClientRects().length === 1;
    }''')
    expect(page.locator('main')).to_have_css('opacity', '1')
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'local-playlist-table-{width}.png'),
                    full_page=True)
    # Every column fits before the browser tries to scroll a requested control into view.
    row.locator('.col-length').scroll_into_view_if_needed()
    length = row.locator('.col-length').bounding_box()
    bounds = card.bounding_box()
    assert bounds['x'] <= length['x'] < length['x'] + length['width'] <= bounds['x'] + bounds['width']
    menu = row.get_by_role('button', name='More actions for First local')
    menu.scroll_into_view_if_needed()
    assert menu.evaluate('''element => {
      const menu = element.getBoundingClientRect();
      const card = element.closest('.local-track-card').getBoundingClientRect();
      return menu.left >= card.left && menu.right <= card.right;
    }''')
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'local-playlist-table-{width}-scrolled.png'),
                    full_page=True)
    expect(menu).to_be_visible()
    expect(row.locator('.local-track-state')).to_be_visible()

    if width == 1040:
        table.get_by_role('link', name='Folder', exact=True).click()
        expect(table.locator('.local-folder-column')).to_have_attribute('aria-sort', 'ascending')
        assert table.locator('thead th').evaluate_all('''headers => headers.every(
          header => header.scrollWidth <= header.clientWidth + 1)''')
        table.get_by_role('link', name='Song', exact=True).click()
        expect(table.locator('.local-title-column')).to_have_attribute('aria-sort', 'ascending')

    row.get_by_role('button', name='More actions for First local').click()
    expect(page.get_by_role('menuitem', name='Review identification')).to_be_visible()
    expect(page.get_by_role('menuitem', name='Remove from playlist')).to_have_count(0)
    page.get_by_role('menuitem', name='Edit Metadata').click()
    dialog = page.get_by_role('dialog', name='Edit Metadata')
    expect(dialog).to_be_visible()
    expect(dialog.get_by_label('Album', exact=True)).to_have_value('Local release')
    dialog.get_by_role('button', name='Close metadata dialog').click()
    row.get_by_role('button', name='More actions for First local').click()
    page.get_by_role('menuitem', name='Review identification').click()
    expect(page.get_by_role('dialog', name='Recording match')).to_be_visible()


def test_playlist_source_picker_keeps_pin_and_offers_recovery(mixed_app, page, store, request):
    base, playlist, _ = mixed_app
    page.set_viewport_size({'width': 1440, 'height': 900})
    occurrence = store.playlists.device_playlist(playlist)['entries'][0]['id']
    page.goto(f'{base}/playlist/{playlist}')
    row = page.locator(f'#playlist-track-body tr[data-occurrence="{occurrence}"]')
    row.hover()
    row.get_by_role('button', name='More actions for First YouTube').click()
    expect(page.get_by_role('menuitem', name='Repeat after this')).to_have_count(0)
    page.get_by_role('menuitem', name='Choose audio source').click()
    dialog = page.get_by_role('dialog', name='Choose audio source')
    expect(dialog).to_be_visible()
    expect(dialog.get_by_text('Choose how this recording plays.', exact=False)).to_be_visible()
    dialog.get_by_text('Pin one specific copy').click()
    dialog.get_by_label('This YouTube source').check()
    with page.expect_navigation():
        with page.expect_response(lambda response: response.url.endswith(f'/playlist/{playlist}/source/{occurrence}')
                                  and response.request.method == 'POST') as saved_response:
            dialog.get_by_role('button', name='Use this source').click()
    assert saved_response.value.status == 200, saved_response.value.text()
    saved = store.playlists.device_playlist(playlist)['entries'][0]
    assert saved['id'] == occurrence and saved['source_pin_id'] == saved['track_source_id']

    store.tracks.upsert_track('video-a', 'First YouTube', 'Artist', '', 1, available=0)
    page.reload()
    row = page.locator(f'#playlist-track-body tr[data-occurrence="{occurrence}"]')
    page.wait_for_function("document.querySelector('[role=dialog][aria-label=\"Choose audio source\"]') !== null")
    missing = row.get_by_role('button', name='Chosen audio unavailable · Review choice')
    expect(missing).to_be_visible()
    row.hover()
    row.locator('button.pl-play').click()
    expect(dialog).to_be_visible()
    expect(dialog.get_by_text('No audio copy of this recording is available right now.', exact=False)).to_be_visible()
    expect(dialog.get_by_label('Local music only')).to_be_hidden()
    expect(dialog.get_by_label('YouTube only')).to_be_hidden()
    dialog.get_by_label('Automatic · clear saved choice').check()
    page.screenshot(path=Path(request.config.getoption('output')) / 'playlist-source-recovery.png', full_page=True)
    with page.expect_navigation():
        with page.expect_response(lambda response: response.url.endswith(f'/playlist/{playlist}/source/{occurrence}')
                                  and response.request.method == 'POST') as reset_response:
            dialog.get_by_role('button', name='Clear saved choice').click()
    assert reset_response.value.status == 200, reset_response.value.text()
    expect(row.get_by_role('button', name='Chosen audio unavailable · Review choice')).to_have_count(0)
    expect(row.get_by_text('No playable audio copy available')).to_be_visible()
    assert page.request.get(f'{base}/playback/playlist/{playlist}/{occurrence}').json()['entry'] is None
    assert store.playlists.device_playlist(playlist)['entries'][0]['source_pin_id'] is None
    page.screenshot(path=Path(request.config.getoption('output')) / 'playlist-audio-unavailable.png', full_page=True)


def test_unavailable_source_policy_cannot_be_saved_again_as_playable(mixed_app, page, store, request):
    base, playlist, _ = mixed_app
    occurrence = store.playlists.device_playlist(playlist)['entries'][0]['id']
    page.goto(f'{base}/playlist/{playlist}')
    row = page.locator(f'#playlist-track-body tr[data-occurrence="{occurrence}"]')
    row.hover()
    row.get_by_role('button', name='More actions for First YouTube').click()
    page.get_by_role('menuitem', name='Choose audio source').click()
    dialog = page.get_by_role('dialog', name='Choose audio source')
    dialog.get_by_label('YouTube only').check()
    with page.expect_navigation():
        dialog.get_by_role('button', name='Use this source').click()
    assert store.playlists.device_playlist(playlist)['entries'][0]['playback_source_policy'] == 'youtube'

    store.tracks.upsert_track('video-a', 'First YouTube', 'Artist', '', 1, available=0)
    page.reload()
    row = page.locator(f'#playlist-track-body tr[data-occurrence="{occurrence}"]')
    row.get_by_role('button', name='Chosen audio unavailable · Review choice').click()
    expect(dialog).to_be_visible()
    expect(dialog.get_by_label('YouTube only')).to_be_disabled()
    expect(dialog.get_by_text('No audio copy of this recording is available right now.', exact=False)).to_be_visible()
    page.screenshot(path=Path(request.config.getoption('output')) / 'playlist-unavailable-policy.png', full_page=True)
    expect(dialog.get_by_role('button', name='Use this source')).to_be_disabled()
    dialog.get_by_label('Automatic · clear saved choice').check()
    clear = dialog.get_by_role('button', name='Clear saved choice')
    expect(clear).to_be_enabled()
    with page.expect_navigation():
        clear.click()
    assert store.playlists.device_playlist(playlist)['entries'][0]['playback_source_policy'] is None
    row = page.locator(f'#playlist-track-body tr[data-occurrence="{occurrence}"]')
    expect(row.get_by_text('No playable audio copy available')).to_be_visible()


def test_generated_redirect_without_a_mirror_starts_the_complete_local_playlist(mixed_app, page, store):
    from yt_playlist.repos import recording_selection

    base, _, music = mixed_app
    for index, path in enumerate(sorted(music.rglob('*.wav'))):
        path.write_bytes(audio_fixture(60 + index))
    scan_folder(page, base, music)
    page.goto(f'{base}/library/local')
    recording_selection.prepare(store)
    tracks = sorted(store.tracks.local_sources.local_playback_sources(), key=lambda row: row['id'])
    assert len(tracks) == 2
    assert len({row['recording_id'] for row in tracks}) == 2
    data = {'name': 'Generated local order', 'tracks': json.dumps([
        {'recording_id': row['recording_id']}
        for row in tracks])}
    with page.expect_response(lambda response: response.url.endswith('/home/generate')) as generated:
        page.evaluate('''values => {
          const target = document.createElement('div'); document.querySelector('main').append(target);
          htmx.ajax('POST', '/home/generate', {target, swap: 'innerHTML', values});
        }''', data)
    assert generated.value.status == 200
    assert 'data-generated-playlist=' in generated.value.text(), generated.value.text()
    assert 'hx-redirect' not in generated.value.headers
    saved = next(row for row in store.playlists.get_playlists() if row.title == data['name'])
    page.wait_for_url(f'{base}/playlist/{saved.id}')
    expect(page.locator('#playlist-track-body > tr')).to_have_count(2)
    page.wait_for_function('''id => {
      const state = window.playbackController.state();
      return state?.entry.recordingId === id && !state.starting && !state.paused &&
        [...document.querySelectorAll('audio')].some(audio => !audio.paused && audio.currentTime > 0);
    }''', arg=tracks[0]['recording_id'])
    assert saved.provider_playlist_id is None
    assert [row['recording_id'] for row in store.playlists.device_playlist(saved.id)['entries']] == [
        row['recording_id'] for row in tracks]


@pytest.mark.parametrize('identified', [True])
def test_local_metadata_uses_shared_genre_lookup(mixed_app, page, store, monkeypatch, request, identified):
    base, _, music = mixed_app
    page.set_viewport_size({'width': 1440, 'height': 1000})
    scan_folder(page, base, music)
    if identified:
        connect_acoustid(page, base)
    page.goto(f'{base}/library/local')
    row = page.get_by_role('row').filter(has=page.get_by_role('link', name='First local', exact=True))
    expect(row).to_be_visible()
    if identified:
        expect(row.locator('.local-track-state')).to_have_count(0, timeout=10000)
    local_id = json.loads(row.locator('.song-menu-trigger').get_attribute('data-song'))['local_id']
    source = store.conn.execute('SELECT id,recording_id FROM track_sources WHERE local_id=?', (local_id,)).fetchone()
    selected_id = store.tracks.recording_detail(source['recording_id'])['id'] if identified else source['id']
    attempts = []

    def lookup(current, tracks, _config, progress):
        track, = tracks
        attempts.append((track['id'], track['recording_id']))
        provider_result(current, track['id'], 'lastfm', {'genre': 'Ambient'},
                        now=time(), run_id='lookup')
        progress({'type': 'done'})

    monkeypatch.setattr('yt_playlist.providers.waterfall.run_waterfall', lookup)
    row.get_by_role('button', name='More actions', exact=False).click()
    page.get_by_role('menuitem', name='Edit Metadata').click()
    dialog = page.get_by_role('dialog', name='Edit Metadata')
    expect(dialog.get_by_label('Title', exact=True)).to_have_value('First local')
    genre = dialog.get_by_label('Genre', exact=True)
    genre.fill('Dream Metal')
    button = dialog.get_by_role('button', name='Look up genres', exact=True)
    button.click()
    suggestion = dialog.get_by_role('button', name='Ambient lastfm', exact=True)
    expect(suggestion).to_be_visible()
    expect(genre).to_have_value('Dream Metal')
    expect(button).to_be_enabled()
    assert attempts == [(selected_id, source['recording_id'])]
    suggestion.click()
    expect(genre).to_have_value('Ambient')
    page.screenshot(path=Path(request.config.getoption('output')) / f'local-genre-lookup-{identified}.png')
    dialog.get_by_role('button', name='Save changes', exact=True).click()
    expect(dialog).to_be_hidden()
    row.get_by_role('button', name='More actions', exact=False).click()
    page.get_by_role('menuitem', name='Edit Metadata').click()
    expect(dialog.get_by_label('Genre', exact=True)).to_have_value('Ambient')
    expect(dialog.get_by_role('button', name='Ambient lastfm', exact=True)).to_be_visible()
    dialog.get_by_role('button', name='Cancel', exact=True).click()
    assert page.request.get(base + '/songs/metadata', params={'local_id': 'local-missing'}).status == 404


def test_local_library_tab_follows_registered_folders(mixed_app, page):
    base, _, music = mixed_app
    empty_folder = music / 'empty'
    empty_folder.mkdir()
    page.goto(f'{base}/setup?tab=local-music')
    local_tab = page.get_by_role('navigation').get_by_role('link', name='Local', exact=True)
    expect(local_tab).to_be_hidden()

    page.get_by_label('Music folder', exact=True).fill(str(empty_folder))
    page.get_by_role('button', name='Scan folder').click()
    expect(page.get_by_text('No supported audio files found in this folder.')).to_be_visible()
    open_local_tracks(page)
    expect(page.get_by_text('Scan a music folder to add tracks.')).to_be_visible()
    expect(page.get_by_role('button', name='Tools', exact=True)).not_to_have_class(re.compile(r'\bactive\b'))

    page.goto(f'{base}/setup?tab=local-music')
    expect(local_tab).not_to_have_attribute('aria-current', 'page')
    page.get_by_role('button', name=f'Remove {empty_folder}').click()
    expect(local_tab).to_be_hidden()
    page.reload()
    expect(local_tab).to_be_hidden()


def test_local_table_plays_and_edits_unidentified_files_and_shares_folders(mixed_app, page):
    base, _, music = mixed_app
    page.goto(f'{base}/setup?tab=local-music')
    page.get_by_label('Music folder', exact=True).fill(str(music))
    page.get_by_role('button', name='Scan folder').click()
    setup = page.get_by_role('tabpanel', name='Local music')
    expect(setup.get_by_role('status')).to_have_text('Folder scanned.')
    expect(setup.get_by_role('complementary', name='AcoustID needs setup')).to_be_visible()
    expect(setup.get_by_text('in catalog', exact=False)).to_have_count(0)
    expect(setup.get_by_role('button', name='Identify tracks')).to_have_count(0)
    expect(setup.get_by_text('First local.wav', exact=False)).to_have_count(0)
    second_folder = music.parent / 'Other music'
    second_folder.mkdir()
    (second_folder / 'Unsigned.wav').write_bytes(audio_fixture(1))
    open_local_tracks(page)
    expect(page.get_by_role('complementary', name='AcoustID needs setup')).to_be_visible()
    page.get_by_text('Manage folders', exact=True).click()
    page.get_by_label('Music folder', exact=True).fill(str(second_folder))
    page.get_by_role('button', name='Scan folder').click()
    table = page.get_by_role('table', name='All local tracks')
    expect(table.get_by_role('row')).to_have_count(4)
    page.goto(f'{base}/setup?tab=local-music')
    folders = page.get_by_role('list', name='Registered music folders')
    expect(folders.get_by_role('listitem')).to_have_count(2)
    page.get_by_role('button', name=f'Remove {second_folder}').click()
    expect(folders.get_by_role('listitem')).to_have_count(1)
    assert (second_folder / 'Unsigned.wav').is_file()
    open_local_tracks(page)
    page.get_by_role('link', name='Unidentified 2', exact=True).click()
    table = page.get_by_role('table', name='Unidentified local tracks')
    expect(table.get_by_role('columnheader', name='Folder')).to_be_visible()
    row = table.get_by_role('row').filter(has_text='First local')
    row.get_by_role('button', name='More actions', exact=False).click()
    page.get_by_role('menuitem', name='Edit Metadata').click()
    editor = page.get_by_role('dialog', name='Edit Metadata')
    editor.get_by_label('Title').fill('Renamed local')
    editor.get_by_label('Album').fill('Edited release')
    with page.expect_response(lambda response: response.request.method == 'POST' and '/metadata' in response.url,
                              timeout=8000) as save:
        editor.get_by_role('button', name='Save changes', exact=True).click()
    assert save.value.status == 200, save.value.text()
    expect(editor).to_be_hidden()
    edited = table.get_by_role('row').filter(has_text='Renamed local')
    edited.get_by_role('button', name='More actions', exact=False).click()
    page.get_by_role('menuitem', name='Edit Metadata').click()
    editor.get_by_label('Artist').fill('Local artist')
    write_count = 0

    def lose_save_receipt(route):
        nonlocal write_count
        if route.request.method == 'POST':
            write_count += 1
            assert route.fetch().ok
            route.abort()
        else:
            route.continue_()

    page.route('**/songs/metadata', lose_save_receipt)
    editor.get_by_role('button', name='Save changes', exact=True).click()
    expect(editor).to_be_hidden()
    expect(edited.get_by_text('Local artist', exact=True)).to_be_visible()
    assert write_count == 1
    page.unroute('**/songs/metadata', lose_save_receipt)
    page.get_by_role('searchbox', name='Search local tracks').fill('edited release')
    page.get_by_role('button', name='Search', exact=True).click()
    expect(table.get_by_role('row')).to_have_count(2)
    page.get_by_role('button', name='Play Renamed local').click()
    dock = page.locator('.global-now-playing')
    expect(dock.locator('.hs-now-title')).to_have_text('Renamed local')
    expect(dock.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    page.get_by_role('link', name='Albums', exact=True).click()
    expect(page.get_by_role('heading', name='Albums', exact=True)).to_be_visible()
    expect(page.get_by_role('link', name='Local release')).to_have_count(0)
    expect(dock.locator('.hs-now-title')).to_have_text('Renamed local')


def test_flatpak_folder_recovery_is_available_in_local_and_setup(mixed_app, page, monkeypatch, request):
    monkeypatch.setenv('FLATPAK_ID', 'com.tuneconsole.TuneConsole')
    base, _, music = mixed_app
    page.goto(f'{base}/setup?tab=local-music')
    page.get_by_label('Music folder', exact=True).fill(str(music))
    page.get_by_role('button', name='Scan folder').click()
    expect(page.get_by_text('Folder scanned.', exact=True)).to_be_visible()
    hidden = music.with_name('music-hidden-from-app')
    music.rename(hidden)
    try:
        page.get_by_role('button', name=f'Rescan {music}', exact=True).click()
        expect(page.get_by_text('This music folder is unavailable.', exact=False)).to_be_visible()
        for path in ('/setup?tab=local-music', '/library/local'):
            page.goto(base + path)
            if path == '/library/local':
                page.get_by_text('Manage folders', exact=True).click()
            page.get_by_text('Restore folder access in Flatpak', exact=True).click()
            expect(page.locator('.local-folder-access pre')).to_contain_text('--filesystem=')
            expect(page.locator('.local-folder-access pre')).to_contain_text(str(music) + ':ro')
            expect(page.get_by_text('Your saved tracks stay in the library', exact=False)).to_be_visible()
        page.screenshot(path=Path(request.config.getoption('output')) / 'flatpak-folder-recovery.png', full_page=True)
    finally:
        hidden.rename(music)
    page.get_by_role('button', name=f'Rescan {music}', exact=True).click()
    expect(page.get_by_text('Folder scanned.', exact=True)).to_be_visible()
    expect(page.get_by_text('Restore folder access in Flatpak', exact=True)).to_have_count(0)


def test_related_local_and_youtube_versions_render_without_editor(mixed_app, page, store, request):
    base, _, music = mixed_app
    scan_folder(page, base, music)
    local = store.tracks.local_sources.local_playback_sources()[0]
    store.tracks.edit_recording_relationships('video-a', 'link', now=20,
                                               kind='remix_of', other_recording=local['recording_id'])
    page.goto(f'{base}/track/video-a')
    section = page.locator('#track-variants')
    expect(section.get_by_role('table', name='Versions', exact=True).locator('tbody tr')).to_have_count(2)
    expect(section.get_by_role('link', name='First local')).to_be_visible()
    expect(section.get_by_text('Remix / Local', exact=True)).to_be_visible()
    expect(section.locator('form, details')).to_have_count(0)
    assert page.request.post(f'{base}/track/video-a/relationships', form={'action': 'unlink'}).status == 404
    page.screenshot(path=Path(request.config.getoption('output')) / 'related-local-variants.png', full_page=True)


def test_identification_progress_leaves_local_file_controls_available(mixed_app, page, monkeypatch):
    base, _, music = mixed_app
    lookup = musicbrainz.recording_details
    release_lookup = Event()

    def wait_for_lookup(*args, **kwargs):
        assert release_lookup.wait(20)
        return lookup(*args, **kwargs)

    monkeypatch.setattr(musicbrainz, 'recording_details', wait_for_lookup)
    scan_folder(page, base, music)
    connect_acoustid(page, base)
    page.goto(f'{base}/library/local')

    try:
        expect(page.get_by_text('Identifying local tracks…', exact=True)).to_be_visible(timeout=10_000)
        page.get_by_role('button', name='Play First local').click()
        expect(page.locator('.global-now-playing').get_by_role('button', name='Pause', exact=True)).to_be_visible()
    finally:
        release_lookup.set()
    wait_for_tagged_file(page)


@pytest.mark.parametrize('width,named', [(1440, True)])
def test_local_identification_shows_candidates_and_confirms_selected_recording(mixed_app, page, monkeypatch, request, store, width, named):
    base, _, music = mixed_app
    read_tags = local_audio_files.read_audio_tags

    def tagged_second(root, row, probe):
        tags = read_tags(root, row, probe)
        # A title without an artist cannot corroborate a unique automatic match.
        # Keep the two named alternatives available for the listener to review.
        return {**tags, 'title': 'Second local', 'artist': '', 'tagged': True} if tags.get('duration') == 2 else tags

    monkeypatch.setattr(local_audio_files, 'read_audio_tags', tagged_second)
    lookup = acoustid.lookup
    details = musicbrainz.recording_details
    other = 'c4a023d2-dafb-4ef7-9cb4-ef1a85b971d0'
    ruled_out = 'c4a023d2-dafb-4ef7-9cb4-ef1a85b971d1'
    store.tracks.upsert_track('comparison', 'Second local', 'Artist', 'Original album', 2, 1)
    cover = 'https://example.org/candidate-cover.svg'
    monkeypatch.setattr(coverart, 'front_cover', lambda *_: cover)
    page.route(cover, lambda route: route.fulfill(content_type='image/svg+xml', body=(
        '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80">'
        '<rect width="80" height="80" fill="#547d72"/><circle cx="40" cy="40" r="28" fill="#243d43"/></svg>')))

    def ambiguous(*args, **kwargs):
        results = lookup(*args, **kwargs)
        if args[1] == 2:
            leading, = results
            return [FingerprintMatch(leading.recording_id, 'fixture', .99,
                                     'Second local' if named else '', 'Artist' if named else '', 2),
                    FingerprintMatch(other, 'fixture', .93, 'Different mix', 'Artist', 2),
                    FingerprintMatch(ruled_out, 'fixture', .92, 'Wrong length', 'Artist', 2)]
        return results

    monkeypatch.setattr(acoustid, 'lookup', ambiguous)
    def review_details(reference, **kwargs):
        original = details(reference, **kwargs)
        if reference.endswith('3'):
            return original
        return {**original, 'title': ('Wrong length' if reference == ruled_out else
                                     'Different mix' if reference == other else 'Second local'),
                'length': 20000 if reference == ruled_out else 2000, 'first-release-date': '2004-01-01',
                'releases': [{'id': '11111111-1111-4111-8111-111111111111',
                              'title': 'Original album' if reference != other else 'Remix album', 'date': '2004'}]}

    monkeypatch.setattr(musicbrainz, 'recording_details', review_details)
    page.set_viewport_size({'width': width, 'height': 1000})
    scan_folder(page, base, music)
    connect_acoustid(page, base)
    page.goto(f'{base}/library/local')

    row = page.get_by_role('row').filter(has_text='Second local')
    expect(row.get_by_role('button', name='Recording match needs review. Identification details for Second local')).to_be_visible(timeout=10_000)
    row.get_by_role('button', name='Recording match needs review. Identification details for Second local').click()
    review = page.get_by_role('dialog', name='Which recording is this?')
    expect(review.get_by_text('Unidentified · Recording match needs review', exact=True)).to_be_visible()
    expect(review.get_by_role('link', name='Different mix')).to_be_visible()
    expect(review.get_by_role('button', name='Confirm recording')).to_have_count(2)
    expect(review.get_by_role('link', name='Wrong length', exact=True)).to_have_count(0)
    expect(review.get_by_text('About recording matches', exact=True)).to_have_count(0)
    expect(review.locator('details.catalog-review-versions')).to_have_count(0)
    expect(review.get_by_role('heading', name='Compare YouTube videos (1)')).to_be_visible()
    expect(review.locator('.catalog-review-versions form')).to_have_count(0)
    expect(review.locator('.catalog-review-versions').get_by_role('link', name='Second local')).to_be_visible()
    confirm_form = review.locator('form[hx-post$="/confirm"]').first
    rejected = page.request.post(base + confirm_form.get_attribute('hx-post'), form={
        'token': confirm_form.locator('[name="token"]').input_value(), 'recording': ruled_out})
    assert 'This recording changed' in rejected.text()
    assert 'x-local-recording-selected' not in rejected.headers
    expect(review.get_by_role('button', name='Close', exact=True)).to_be_visible()
    page.screenshot(path=Path(request.config.getoption('output')) / f'local-identification-status-{width}.png')
    association = page.locator('#local-recording-association')
    leading = association.get_by_role('list', name='Possible recordings', exact=True).locator('.recording-choice').filter(has=page.get_by_role('link', name='Second local', exact=True))
    expect(leading.get_by_role('link', name='Second local', exact=True)).to_be_visible()
    expect(leading).to_contain_text('Artist')
    expect(association.get_by_role('heading', name='This file')).to_be_visible()
    file_row = association.locator('.recording-comparison-file')
    file_preview = file_row.get_by_role('button', name='Play this file')
    assert file_preview.evaluate('''element => {
      const button = element.getBoundingClientRect();
      const row = element.parentElement.getBoundingClientRect();
      return button.left >= row.left && button.right <= row.right
        && button.top >= row.top && button.bottom <= row.bottom;
    }''')
    file_row.hover()
    expect(file_preview).to_have_css('opacity', '1')
    expect(association.get_by_role('heading', name='Which recording is this?')).to_be_visible()
    expect(association.get_by_text('Choose a recording only when its name, version and length fit the file.', exact=False)).to_have_count(0)
    expect(association.locator('details.recording-fingerprint-evidence').first.get_by_text(
        'Audio fingerprint similarity:', exact=False)).to_be_hidden()
    expect(leading).to_contain_text('Original album')
    expect(leading).to_contain_text('2004')
    expect(leading).to_contain_text('0:02')
    expect(leading.locator('.recording-candidate-art img')).to_have_attribute('src', cover)
    assert leading.locator('.recording-candidate-art img').evaluate('image => image.complete && image.naturalWidth > 0')
    preview = leading.get_by_role('button', name='Play this file to compare with Second local')
    leading.locator('.recording-candidate-art').hover()
    expect(preview).to_have_css('opacity', '1')
    expect(association.get_by_role('listitem').filter(has_text='Different mix')).to_contain_text(
        'The title differs from this file.')
    association.screenshot(path=Path(request.config.getoption('output')) / f'track-recording-review-{width}.png')
    page.screenshot(path=Path(request.config.getoption('output')) / f'track-recording-review-page-{width}.png',
                    full_page=True)
    leading.get_by_role('button', name='Confirm recording').click()
    expect(page.locator('dialog.local-recording-review')).to_have_count(0, timeout=10000)
    expect(row.locator('.local-track-state')).to_have_count(0)
    row.get_by_role('button', name='More actions for Second local').click()
    page.get_by_role('menuitem', name='Review identification').click()
    expect(association.get_by_role('button', name='Unlink recording')).to_be_visible(timeout=10000)
    association.get_by_role('button', name='Undo last review').click()
    expect(association.get_by_text('Unidentified · Recording match needs review', exact=True)).to_be_visible()
    wrong = association.locator('.recording-choice').filter(has=page.get_by_role('link', name='Different mix'))
    wrong.get_by_role('button', name='Reject').click()
    expect(wrong).to_have_count(0)
    association.get_by_role('button', name='Undo last review').click()
    expect(wrong.get_by_role('button', name='Reject')).to_be_visible()
    review.get_by_role('button', name='Close').click()
    row.get_by_role('link', name='Second local', exact=True).click()
    expect(page.locator('#local-recording-association')).to_have_count(0)


def test_untagged_artist_conflict_is_visible_before_confirmation(mixed_app, page, monkeypatch, request):
    base, _, music = mixed_app
    (music / 'disc' / 'Sia - Chandelier.wav').write_bytes(audio_fixture(4))
    reference = '11111111-1111-4111-8111-111111111111'
    lookup, details = acoustid.lookup, musicbrainz.recording_details

    def candidate(_encoded, duration, **kwargs):
        if duration == 4:
            return [FingerprintMatch(reference, 'fixture', .99, 'Chandelier', 'Sam Tsui', 4)]
        return lookup(_encoded, duration, **kwargs)

    def recording(recording_id, **kwargs):
        if recording_id == reference:
            return {'id': reference, 'title': 'Chandelier', 'length': 4000,
                    'artist-credit': [{'name': 'Sam Tsui'}]}
        return details(recording_id, **kwargs)

    monkeypatch.setattr(acoustid, 'lookup', candidate)
    monkeypatch.setattr(musicbrainz, 'recording_details', recording)
    page.set_viewport_size({'width': 1440, 'height': 900})
    scan_folder(page, base, music)
    connect_acoustid(page, base)
    page.goto(f'{base}/library/local')
    row = page.get_by_role('row').filter(has_text='Sia - Chandelier')
    row.get_by_role('button', name='Recording match needs review. Identification details for Sia - Chandelier').click()
    review = page.get_by_role('dialog', name='Which recording is this?')
    expect(review.get_by_text('The artist name differs from this file.')).to_be_visible()
    expect(review.get_by_role('button', name='Confirm recording')).to_have_count(0)
    confirmation = review.get_by_role('button', name='Confirm despite artist difference')
    expect(confirmation).to_be_visible()
    review.screenshot(path=Path(request.config.getoption('output')) / 'local-artist-conflict-review.png')
    confirmation.click()
    expect(page.get_by_role('dialog', name='Which recording is this?')).to_have_count(0, timeout=10000)


def test_file_review_waits_for_recording_details_then_confirms_the_reviewed_candidate(mixed_app, page, monkeypatch, request):
    base, _, music = mixed_app
    lookup, details = acoustid.lookup, musicbrainz.recording_details
    available = Event()
    verified = Event()
    confirming = False
    read_tags = local_audio_files.read_audio_tags

    def tagged_second(root, row, probe):
        tags = read_tags(root, row, probe)
        return {**tags, 'title': 'Second local', 'artist': '', 'tagged': True} if tags.get('duration') == 2 else tags

    # Missing artist tags leave the identity unresolved after metadata arrives;
    # complete matching names would now correctly identify it automatically.
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', tagged_second)
    monkeypatch.setattr(local_music, 'LOOKUP_RETRY_SECONDS', .2)
    monkeypatch.setattr(local_identification, 'LOOKUP_RETRY_SECONDS', .2)

    def ambiguous(*args, **kwargs):
        results = lookup(*args, **kwargs)
        if args[1] == 2:
            leading, = results
            return [leading, FingerprintMatch('c4a023d2-dafb-4ef7-9cb4-ef1a85b971d0',
                                             'fixture', .93, 'Different mix', 'Artist', 2)]
        return results

    def delayed(reference, **kwargs):
        if reference.endswith('3'):
            return details(reference, **kwargs)
        if not available.is_set():
            raise local_music.IntegrationUnavailable('musicbrainz', 'Fixture cooldown', 0)
        if reference.endswith('2') and confirming and not verified.is_set():
            raise local_music.IntegrationUnavailable('musicbrainz', 'Fixture verification delay', 0)
        return {**details(reference, **kwargs),
                'title': 'Different mix' if reference.endswith('d0') else 'Second local',
                'disambiguation': 'Studio recording',
                'releases': [{'title': 'Fixture release'}]}

    monkeypatch.setattr(acoustid, 'lookup', ambiguous)
    monkeypatch.setattr(musicbrainz, 'recording_details', delayed)
    scan_folder(page, base, music)
    connect_acoustid(page, base)
    page.goto(f'{base}/library/local')
    row = page.get_by_role('row').filter(has_text='Second local')
    row.get_by_role('button', name=re.compile('Identification details for Second local')).click()
    review = page.get_by_role('dialog', name='Which recording is this?')
    association = page.locator('#local-recording-association')
    leading = association.get_by_role('listitem').filter(has_text='Audio fingerprint similarity: 99%')
    expect(leading).to_have_count(0)
    expect(association.get_by_role('button', name='Confirm recording')).to_have_count(0)
    association.screenshot(path=Path(request.config.getoption('output')) / 'track-candidate-pending.png')
    available.set()
    expect(leading.get_by_role('link', name='Second local', exact=True)).to_be_visible(timeout=10000)
    expect(leading).to_contain_text('Studio recording')
    expect(leading).to_contain_text('Fixture release')
    expect(association.get_by_role('button', name='Unlink recording')).to_have_count(0)
    association.screenshot(path=Path(request.config.getoption('output')) / 'track-candidate-ready.png')
    confirming = True
    leading.get_by_role('button', name='Confirm recording').click()
    expect(association.get_by_text('The recording is being checked in the background.', exact=True)).to_be_visible()
    expect(page.locator('dialog.local-recording-review')).to_be_visible()
    expect(row.locator('.local-track-state')).to_have_count(1)
    verified.set()
    expect(page.locator('dialog.local-recording-review')).to_have_count(0, timeout=10000)
    expect(row.locator('.local-track-state')).to_have_count(0)
    page.reload()
    row.get_by_role('button', name='More actions for Second local').click()
    page.get_by_role('menuitem', name='Review identification').click()
    expect(page.locator('#local-recording-association').get_by_role('button', name='Unlink recording')).to_be_visible()


def test_retry_local_playback_after_startup_and_media_failures(mixed_app, page, pytestconfig):
    base, _, music = mixed_app
    scan_folder(page, base, music)
    page.goto(f'{base}/library/local')

    fail_request = True
    pending_audio = []

    def audio_response(route):
        if fail_request:
            pending_audio.append(route)
        else:
            route.continue_()

    page.route('**/local-audio/*', audio_response)
    page.get_by_role('button', name='Play First local').click()
    dock = page.locator('.global-now-playing')
    page.wait_for_function('window.playbackController.state()?.starting === true')
    expect(dock.locator('.hs-now-title')).to_have_text('First local')
    expect(dock.locator('.hs-now-artist')).to_have_text('Artist')
    expect(dock.locator('[role="status"], [role="alert"]')).to_have_count(0)
    dock.screenshot(path=Path(pytestconfig.getoption('--output')) / 'now-playing-starting.png')
    assert len(pending_audio) == 1
    pending_audio.pop().fulfill(status=404, body='')
    page.wait_for_function('window.playbackController.state()?.failed === true')
    expect(dock.get_by_role('button', name='Play', exact=True)).to_be_visible()
    expect(dock.locator('[role="status"], [role="alert"]')).to_have_count(0)
    expect(dock.locator('.hs-now-title')).to_have_text('First local')
    expect(dock.locator('.hs-now-artist')).to_have_text('Artist')
    dock.screenshot(path=Path(pytestconfig.getoption('--output')) / 'now-playing-start-failure.png')

    fail_request = False
    dock.get_by_role('button', name='Play', exact=True).click()
    expect(dock.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    page.wait_for_function("!document.querySelector('audio').paused")

    page.locator('audio').dispatch_event('error')
    page.wait_for_function('window.playbackController.state()?.failed === true')
    expect(dock.get_by_role('button', name='Play', exact=True)).to_be_visible()
    expect(dock.locator('[role="status"], [role="alert"]')).to_have_count(0)
    expect(dock.locator('.hs-now-title')).to_have_text('First local')
    dock.get_by_role('button', name='Play', exact=True).click()
    expect(dock.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    page.wait_for_function("!document.querySelector('audio').paused")


def test_local_dock_seeks_and_resumes_at_the_saved_position(mixed_app, page):
    base, _, music = mixed_app
    browser_errors = []
    page.on('pageerror', lambda error: browser_errors.append(str(error)))
    page.on('console', lambda message: browser_errors.append(message.text) if message.type == 'error' else None)
    # Seeking and reloading need a track long enough to remain active during UI waits.
    (music / 'disc' / 'First local.wav').write_bytes(audio_fixture(15))
    scan_folder(page, base, music)
    page.goto(f'{base}/library/local')
    # The dock must have a seek range even if Pause beats the first progress event.
    page.evaluate("""() => window.addEventListener('playback-local-progress',
        event => event.stopImmediatePropagation(), true)""")
    page.get_by_role('button', name='Play First local').click()
    dock = page.locator('.global-now-playing')
    dock.get_by_role('button', name='Pause', exact=True).click()
    page.wait_for_function("document.querySelector('audio')?.paused")
    position = dock.get_by_role('slider', name='Seek track')
    position.press('Home')
    position.press('ArrowRight')
    position.press('Tab')
    page.wait_for_function("Math.abs(window.playbackController.state().position - 1) < 0.05")

    page.reload()
    play = dock.get_by_role('button', name='Play', exact=True)
    expect(play).to_be_visible()
    assert page.evaluate("document.querySelector('audio')?.paused ?? true")
    play.click()
    page.wait_for_function("""() => {
        const audio = document.querySelector('audio');
        return audio && !audio.paused && audio.currentTime >= 1;
    }""", timeout=5000)
    assert not [error for error in browser_errors if 'likeStatus' in error or 'Alpine Expression Error' in error]


def test_confirmed_sources_share_one_track_and_saved_playlist_uses_available_audio(
        mixed_app, page, monkeypatch, store, request):
    base, playlist, music = mixed_app
    store.tracks.upsert_track('video-a', 'First YouTube', 'Artist', '', 1, available=1,
                             thumbnail='/static/vibes/relax.webp')
    reference = '4068ba5d-9d37-4fed-880c-f4b9987274d3'
    monkeypatch.setattr(musicbrainz, '_get', lambda path, params: {'id': reference, 'relations': []})
    scan_folder(page, base, music)
    connect_acoustid(page, base)
    page.goto(f'{base}/library/local')
    wait_for_tagged_file(page)

    page.goto(f'{base}/track/video-a')
    versions = page.get_by_role('table', name='Versions', exact=True)
    expect(versions.locator('tbody tr')).to_have_count(1)
    recording = store.tracks.recording_for_source('video-a')
    store.tracks.edit_recording_relationships('video-a', 'confirm_musicbrainz_recording',
                                               now=20, expected_recording=recording,
                                               reference=reference, candidate=None)
    page.reload()
    # This fixture has one YouTube video and one identified file for this recording.
    expect(versions.locator('tbody tr')).to_have_count(2)
    expect(versions.locator('tr[data-vid="video-a"]')).to_have_count(1)
    expect(versions.locator('tr[data-vid=""]')).to_have_count(1)
    expect(versions.get_by_role('link', name=reference, exact=True)).to_be_visible()
    youtube_recording = store.tracks.recording_for_source('video-a')
    local, = (row for row in store.tracks.local_sources.local_playback_sources()
              if row['recording_id'] == youtube_recording)
    page.goto(f'{base}/library/local')
    local_row = page.locator('.local-track-table tbody tr').filter(has_text='First YouTube')
    cover = local_row.locator('.local-track-art img')
    expect(cover).to_have_attribute('src', '/static/vibes/relax.webp')
    expect(cover).to_be_visible()
    page.wait_for_function("document.querySelector('.local-track-art img')?.naturalWidth > 0")
    local_row.hover()
    expect(local_row.get_by_role('button', name='Play First YouTube', exact=True)).to_be_visible()
    page.screenshot(path=Path(request.config.getoption('output')) / 'matched-local-artwork.png', full_page=True)
    page.goto(f'{base}/track/{local["local_id"]}')
    expect(page).to_have_url(re.compile(rf'{re.escape(base)}/track/recording/{youtube_recording}(?:\?.*)?$'))
    store.tracks.edit_recording_relationships('video-a', 'link', now=21,
                                               kind='remix_of', other_video='video-b')
    page.reload()
    expect(versions.get_by_role('link', name='First local', exact=True)).to_have_count(0)
    page.goto(f'{base}/track/video-b')
    expect(versions.locator('.track-variant-variation').filter(has_text='YouTube').locator('..').get_by_role('link', name='First YouTube', exact=True)).to_have_attribute(
        'href', f'/track/recording/{youtube_recording}')

    page.keyboard.press('Control+k')
    dialog = page.get_by_role('dialog', name='Search music')
    dialog.get_by_role('searchbox', name='Search music').fill('First')
    expect(dialog.get_by_label('Song source')).to_have_count(0)
    expect(dialog.locator(f'a[href="/track/recording/{youtube_recording}"]')).to_have_count(1)
    dialog.get_by_role('button', name='Close music search').click()

    created = page.request.post(f'{base}/api/music/playlists', data={'name': 'Exact sources',
        'tracks': [{'track_id': youtube_recording, 'source_id': local['id']}]})
    assert created.ok, created.text()
    saved = created.json()
    pid = int(saved['href'].rsplit('/', 1)[-1])
    page.goto(f'{base}{saved["href"]}')
    source_row = page.locator('.srow').first
    source_row.hover()
    source_row.get_by_role('button', name='More actions for First YouTube').click()
    page.get_by_role('menuitem', name='Choose audio source').click()
    source_dialog = page.get_by_role('dialog', name='Choose audio source')
    expect(source_dialog.get_by_label('Local music only')).to_be_visible()
    expect(source_dialog.get_by_label('YouTube only')).to_be_visible()
    expect(source_dialog.get_by_role('radio')).to_have_count(3)
    expect(source_dialog.get_by_text('This local file')).to_be_hidden()
    page.screenshot(path=Path(request.config.getoption('output')) / 'dual-source-choice.png', full_page=True)
    source_dialog.get_by_role('button', name='Cancel').click()
    store.tracks.upsert_track('video-a', 'First YouTube', 'Artist', '', 1, available=0)
    page.goto(f'{base}{saved["href"]}')
    row = page.locator('.srow').first
    expect(row).to_be_visible()
    dock = page.locator('.global-now-playing')
    row.locator('.pl-play').click()
    expect(dock.locator('.hs-now-title')).to_have_text('First YouTube')
    page.wait_for_function('document.querySelector("audio")?.paused === false')
    primary_url = page.locator('audio').get_attribute('src')

    original = music / 'disc' / 'First local.wav'
    duplicate = music / 'disc' / 'Z duplicate.wav'
    duplicate.write_bytes(original.read_bytes())
    page.goto(f'{base}/setup?tab=local-music')
    page.get_by_label('Music folder', exact=True).fill(str(music))
    page.get_by_role('button', name='Scan folder').click()
    expect(page.get_by_text('Folder scanned.', exact=True)).to_be_visible()
    open_local_tracks(page)
    expect(page.get_by_role('table').get_by_role('link', name='First YouTube', exact=True)).to_have_count(2, timeout=10_000)
    page.goto(f'{base}{saved["href"]}')

    original.rename(music / 'offline.wav')
    remote = []
    playback = {}

    def play_video(route):
        assert page.evaluate('[...document.querySelectorAll("audio")].every(audio => audio.paused)')
        body = route.request.post_data_json
        remote.append(body['url'].split('=')[-1])
        # The app names its own playback intent; actual output reports that identity.
        playback['id'] = body.get('playbackId') or 'fallback-playback'
        push()
        route.fulfill(json={'ok': True, 'playback_id': playback['id']})

    def video_sample():
        return {'video_id': remote[-1], 'playback_id': playback['id'],
                'title': 'First YouTube', 'artist': 'Artist',
                'paused': False, 'position': 0.1, 'output_ready': True, 'snapshot_age': 0} if remote else None

    page.route(f'{base}/play', play_video)
    push = mock_playback(page, lambda: {'connected': True, 'now_playing': video_sample()})
    page.route('**/home/tv/takeover', lambda route: route.fulfill(json={'ok': True}))
    # No saved source restriction prevents using another exact copy.
    store.tracks.upsert_track('video-a', 'First YouTube', 'Artist', '', 1, available=0)
    with page.expect_response(lambda response: response.url == f'{base}/api/music/play'
                              and response.request.method == 'POST') as replacement:
        row.locator('.pl-play').click()
    assert replacement.value.json()['status'] == 'playing', {
        'response': replacement.value.json(),
        'playback': page.evaluate('window.playbackController.state()'),
        'audio': page.locator('audio').evaluate_all('elements => elements.map(audio => ({'
            'src: audio.src, paused: audio.paused, error: audio.error?.code}))'),
    }
    page.wait_for_function('document.querySelector("audio")?.paused === false')
    duplicate_url = page.locator('audio').get_attribute('src')
    assert duplicate_url != primary_url
    assert not remote
    dock.get_by_role('button', name='Pause', exact=True).click()
    page.wait_for_function('document.querySelector("audio").paused')
    page.evaluate('window.playbackController.seek(1)')
    page.reload()
    assert page.evaluate('window.playbackController.state()') is not None, page.evaluate(
        'Object.fromEntries(Object.entries(localStorage).filter(([key]) => key.includes("playback")))')
    dock.get_by_role('button', name='Play', exact=True).click()
    page.wait_for_function("""() => {
        const audio = document.querySelector('audio');
        return audio && !audio.paused && audio.currentTime >= 1;
    }""", timeout=5000)
    expect(page.locator('audio')).to_have_attribute('src', duplicate_url)

    duplicate.rename(music / 'duplicate-offline.wav')
    store.tracks.upsert_track('video-a', 'First YouTube', 'Artist', '', 1, available=1)
    with page.expect_request(f'{base}/play'):
        row.locator('.pl-play').click()
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        return state?.entry.source === 'youtube' && !state.starting && !state.paused;
    }''')
    expect(dock.locator('.hs-now-title')).to_have_text('First YouTube')
    expect(dock.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    assert remote == ['video-a']


def test_confirmed_local_album_plays_from_library_and_survives_artist_navigation(mixed_app, page, store, request, record_property):
    base, _, music = mixed_app
    scan_folder(page, base, music)
    connect_acoustid(page, base)
    page.goto(f'{base}/library/local')
    wait_for_tagged_file(page)

    page.get_by_role('link', name='Albums', exact=True).click()
    page.get_by_role('link', name='Local release', exact=True).click()
    album = page.locator('main.page-album')
    expect(album.get_by_role('link', name='First local')).to_be_visible()
    expect(album.get_by_role('button', name='Create a playlist from this album')).to_be_visible()
    expect(album.get_by_role('button', name='Add to your Liked Music')).to_be_visible()
    expect(album.locator('.unavail')).to_have_count(0)
    page.evaluate('''async () => await Promise.all(document.getAnimations().filter(
        animation => Number.isFinite(animation.effect?.getTiming().iterations)
    ).map(animation => animation.finished.catch(() => {})))''')
    cover = album.locator('.track-table .pl-cover').first
    cover.hover()
    expect(cover.locator('.pl-play')).to_be_visible()
    geometry = cover.evaluate('''cover => {
        const play = cover.querySelector('.pl-play');
        const icon = play.querySelector('svg');
        const rect = element => {
            const {x, y, width, height} = element.getBoundingClientRect();
            return {x, y, width, height};
        };
        const style = getComputedStyle(play);
        return {cover: rect(cover), play: rect(play), icon: rect(icon),
                padding: [style.paddingLeft, style.paddingRight]};
    }''')
    record_property('album_play_geometry', geometry)
    for axis, dimension in [('x', 'width'), ('y', 'height')]:
        assert geometry['play'][axis] == pytest.approx(geometry['cover'][axis], abs=.5), geometry
        assert geometry['play'][dimension] == pytest.approx(geometry['cover'][dimension], abs=.5), geometry
        center = geometry['cover'][axis] + geometry['cover'][dimension] / 2
        assert geometry['icon'][axis] + geometry['icon'][dimension] / 2 == pytest.approx(center, abs=.5), geometry
    page.screenshot(path=Path(request.config.getoption('output')) / 'ordinary-recording-album.png')
    with page.expect_response(lambda response: '/playback/local-listen/' in response.url) as heard:
        album.get_by_role('button', name='Play Local release').click()
        dock = page.locator('.global-now-playing')
        expect(dock.get_by_role('button', name='Stop playback', exact=True)).to_have_count(0)
        expect(dock.get_by_role('button', name='Pause', exact=True)).to_be_visible()
        assert store.history.listening_window_plays(0, 10**12) == []
        page.locator('audio').evaluate('audio => { audio.loop = true; }')
        artwork = page.get_by_role('dialog', name='Local release', exact=True)
        expect(artwork).to_be_visible()
        artwork.get_by_role('link', name='Back to tracks', exact=True).click()
        expect(artwork).to_be_hidden()
        expect(album.locator('#album-tracks')).to_be_visible()
        assert page.evaluate('!document.querySelector("audio").paused')
        album.locator('.album-artist').click()
        artist = page.locator('main.page-artist')
        expect(artist.get_by_role('link', name='First local')).to_be_visible()
        expect(artist.get_by_role('table', name='Albums by Artist').get_by_role('link', name='Local release')).to_be_visible()
        expect(dock.locator('.hs-now-title')).to_have_text('First local')
        assert page.evaluate('!document.querySelector("audio").paused')
    assert heard.value.status == 204
    from tests.test_music_search import wait_for_projection
    wait_for_projection(store.playback_feedback.pending, 0)
    listen, = store.history.listening_window_plays(0, 10**12)
    assert listen['account_id'] is None and listen['local_entry_id'] is not None
    assert listen['audible_s'] >= 1.5 and not listen['generated']


@pytest.mark.parametrize('width', [1280])
def test_unavailable_youtube_video_uses_local_copy_without_source_controls(mixed_app, page, store, request, width):
    base, _, music = mixed_app
    page.set_viewport_size({'width': width, 'height': 900})
    scan_folder(page, base, music)
    connect_acoustid(page, base)
    page.goto(f'{base}/library/local')
    wait_for_tagged_file(page)
    reference = '4068ba5d-9d37-4fed-880c-f4b9987274d3'
    store.tracks.upsert_track('matching-video', 'Verified video', 'Artist', '', 3)
    recording = store.tracks.track_detail('matching-video')['recording_id']
    store.tracks.edit_recording_relationships('matching-video', 'confirm_musicbrainz_recording',
        now=10, reference=reference, candidate=None, expected_recording=recording)
    local, = (row for row in store.tracks.local_sources.local_playback_sources()
              if row['recording_id'] == recording)
    pid = store.playlists.repository.create_device_playlist('Ordinary recording',
        [(local['id'], recording, reference)])
    store.tracks.upsert_track('matching-video', 'Verified video', 'Artist', '', 3, available=0)

    page.goto(f'{base}/playlist/{pid}')
    expect(page.get_by_role('heading', name='Ordinary recording', exact=True)).to_be_visible()
    assert page.get_by_role('combobox', name=re.compile('Source for')).count() == 0
    saved = store.playlists.repository.device_playlist(pid)
    occurrence = saved['entries'][0]['id']
    available = page.request.get(f'{base}/playback/playlist/{pid}/{occurrence}')
    assert available.ok and available.json()['entry']['source'] == 'local'

    page.get_by_role('button', name=re.compile('More actions for')).first.click()
    expect(page.get_by_role('menu', name='Song actions')).to_be_visible()
    expect(page.get_by_role('menuitem', name='Playback source', exact=True)).to_have_count(0)
    page.screenshot(path=Path(request.config.getoption('output')) / f'ordinary-playlist-actions-{width}.png')
    page.keyboard.press('Escape')
    page.locator('.pl-play').first.click()
    page.wait_for_function('''() => [...document.querySelectorAll('audio')].some(
        audio => !audio.paused && audio.currentTime > 0 && audio.currentSrc.includes('/local-audio/'))''')
    assert store.playlists.repository.device_playlist(pid)['entries'][0]['recording_id'] == recording


def test_playback_does_not_start_without_cross_tab_ownership(mixed_app, page, store):
    base, _, music = mixed_app
    page.add_init_script("Object.defineProperty(navigator, 'locks', {value: undefined});")
    scan_folder(page, base, music)
    page.goto(f'{base}/library/local')
    page.get_by_role('button', name='Play First local').click()
    expect(page.get_by_text('Use Chrome on localhost to play this track.', exact=True)).to_be_visible()
    assert page.evaluate('[...document.querySelectorAll("audio")].every(audio => audio.paused)')
    assert store.conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0] == 0


def test_another_tab_can_resume_after_the_local_audio_owner_closes(mixed_app, page):
    base, _, music = mixed_app
    scan_folder(page, base, music)
    page.goto(f'{base}/library/local')

    other = page.context.new_page()
    other.goto(f'{base}/library/local')
    row_play = page.get_by_role('table', name='All local tracks').get_by_role('button', name='Play First local', exact=True)
    row_play.click()
    dock = page.locator('.global-now-playing')
    expect(dock.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    page.locator('audio').evaluate('audio => { audio.loop = true; }')
    row_play.evaluate('''button => {
      const advance = window.playbackController.command('next');
      button.click();
      return advance;
    }''')
    expect(dock.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    old_source_stopped = []

    def new_audio(route):
        old_source_stopped.append(page.evaluate('document.querySelector("audio")?.paused ?? true'))
        route.continue_()

    other.route('**/local-audio/*', new_audio)
    other.get_by_role('table', name='All local tracks').get_by_role('button', name='Play First local', exact=True).click()
    other_dock = other.locator('.global-now-playing')
    expect(other_dock.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    other.wait_for_function('''() => {
        const audio = document.querySelector('audio');
        return audio && !audio.paused && audio.currentTime > 0;
    }''')
    assert old_source_stopped and all(old_source_stopped)
    assert page.evaluate('''() => {
        const audio = document.querySelector('audio');
        return audio.paused && !audio.getAttribute('src');
    }''')
    position = other_dock.get_by_role('slider', name='Seek track')
    position.press('Home')
    position.press('ArrowRight')
    other.wait_for_function("Math.abs(document.querySelector('audio').currentTime - 1) < 0.05")
    other.close()
    # The seek can reach storage while the closing tab still owns playback.
    page.wait_for_function('''async () => {
        const state = window.playbackController.state();
        if (!state?.restored || Math.abs(state.position - 1) >= 0.05) return false;
        return !(await navigator.locks.query()).held.some(lock => lock.name === 'tuneconsole-playback');
    }''', timeout=5000)
    dock.get_by_role('button', name='Play', exact=True).click()
    try:
        # Setting currentTime and calling play() can both precede the first audio bytes.
        page.wait_for_function('''() => {
            const audio = document.querySelector('audio');
            return audio && !audio.paused && !audio.seeking && audio.currentTime > 1;
        }''', timeout=10000)
    except PlaywrightTimeoutError:
        pytest.fail(str(page.evaluate('''() => ({state: window.playbackController.state(),
            audio: [...document.querySelectorAll('audio')].map(audio => ({paused: audio.paused,
                position: audio.currentTime, source: audio.currentSrc})),
            html: document.querySelector('.global-now-playing')?.outerHTML.slice(0, 1500)})''')))

    expect(dock.get_by_role('button', name='Pause', exact=True)).to_be_visible()

    # A native request without handoff cannot bypass the current audio owner.
    attempt = page.context.new_page()
    try:
        attempt.goto(f'{base}/library/local')
        native_requests = []

        def deny_native(route):
            native_requests.append(route.request.post_data_json['url'])
            route.fulfill(status=503, json={'ok': False})

        attempt.route('**/play', deny_native)
        assert attempt.evaluate("window.tcPlay('https://music.youtube.com/watch?v=video-a')") is False
        assert native_requests == []
        assert page.evaluate('!document.querySelector("audio").paused')
        assert attempt.evaluate('document.querySelector("audio")?.paused ?? true')
        assert attempt.locator('#playback-error').count() == 0
        attempt.get_by_role('table', name='All local tracks').get_by_role('button', name='Play First local', exact=True).click()
        expect(attempt.locator('.global-now-playing').get_by_role('button', name='Pause', exact=True)).to_be_visible()
        page.wait_for_function('document.querySelector("audio")?.paused ?? true')
    finally:
        attempt.close()


def test_existing_dock_controls_continue_mixed_playback_after_navigation(mixed_app, page, store, record_property):
    base, playlist, music = mixed_app
    remote = {'id': 'before-local', 'end': None, 'commands': []}

    def start_youtube(route):
        assert page.evaluate('Array.from(document.querySelectorAll("audio")).every(audio => audio.paused)')
        if 'local_end_to_youtube_command_ms' not in remote:
            remote['local_end_to_youtube_command_ms'] = page.evaluate('performance.now() - window.localAudioEnded')
        remote['id'] = route.request.post_data_json['url'].split('=')[-1]
        remote['end'] = None
        remote['commands'].append(('play', remote['id']))
        # Play is one-way: the app names its own intent and the extension
        # reports that identity back with the media it actually plays.
        remote['playback_id'] = (route.request.post_data_json.get('playbackId')
                                 or f'playback-{len(remote["commands"])}')
        push()
        route.fulfill(json={'ok': True, 'playback_id': remote['playback_id']})

    def stop_youtube(route):
        remote['commands'].append(('stop', remote['id']))
        remote['id'] = None
        push()
        route.fulfill(json={'ok': True})

    remote_titles = {'video-a': 'First YouTube', 'video-b': 'Second YouTube'}

    def bridge_status():
        video = remote['id']
        playing = ({'video_id': video, 'playback_id': remote['playback_id'],
                    'title': remote_titles.get(video, video), 'artist': 'Artist',
                    'paused': False, 'position': 0.1, 'output_ready': True, 'snapshot_age': 0}
                   if video and video != 'before-local' else None)
        return {'connected': True, 'now_playing': playing, 'last_end': remote['end']}

    push = mock_playback(page, bridge_status)
    page.route(f'{base}/play', start_youtube)
    page.route('**/home/tv/takeover', stop_youtube)
    page.add_init_script("document.addEventListener('ended', event => {"
                         " if (event.target instanceof HTMLAudioElement) window.localAudioEnded = performance.now();"
                         " }, true)")
    page.goto(f'{base}/setup?tab=browser')
    page.evaluate('window.originalController = window.playbackController')
    assert page.evaluate('!!window.originalController')
    pairing = page.get_by_role('tab', name='Pairing')
    local_music = page.get_by_role('tab', name='Local music')
    expect(pairing).to_have_attribute('aria-selected', 'true')
    expect(page.get_by_label('Music folder', exact=True)).to_be_hidden()
    local_music.click()
    expect(local_music).to_have_attribute('aria-selected', 'true')
    page.get_by_label('Music folder', exact=True).fill(str(music))
    page.get_by_role('button', name='Scan folder').click()
    expect(page.get_by_text('Folder scanned.', exact=True)).to_be_visible(timeout=10_000)
    connect_acoustid(page)
    open_local_tracks(page)
    wait_for_tagged_file(page)
    expect(page.get_by_role('table').get_by_role('link', name='Second local', exact=True)).to_be_visible(timeout=10_000)
    page.get_by_role('link', name='Albums', exact=True).click()
    expect(page.get_by_role('link', name='Local release', exact=True)).to_be_visible()
    assert page.evaluate('window.originalController === window.playbackController')
    sources = {store.tracks.recording_detail(row['recording_id'])['title']: row
               for row in store.tracks.local_sources.local_playback_sources()}
    selections = []
    for title, video in [('First local', None), (None, 'video-a'), ('Second local', None), (None, 'video-b')]:
        row = sources[title] if title else store.tracks.track_detail(video)
        selections.append({'track_id': row['recording_id'], 'source_id': row['id']})
    created = page.request.post(f'{base}/api/music/playlists', data={'name': 'Across sources', 'tracks': selections})
    assert created.ok, created.text()
    saved = created.json()
    page.get_by_role('link', name='Playlists', exact=True).click()
    page.locator(f'a.ptitle[href="{saved["href"]}"]').first.click()
    expect(page.get_by_role('heading', name='Across sources')).to_be_visible()
    assert page.evaluate('window.originalController === window.playbackController')
    page.locator('.pl-play').first.click()
    dock = page.locator('.global-now-playing')
    expect(dock.locator('.hs-now-title')).to_have_text('First local')
    seek = dock.get_by_role('slider', name='Seek track')
    expect(seek).to_be_visible()
    page.wait_for_function('document.querySelector("audio")?.currentTime > 0')
    dock.get_by_role('button', name='Pause', exact=True).click()
    expect(dock.get_by_role('button', name='Play', exact=True)).to_be_enabled()
    page.wait_for_function('document.querySelector("audio")?.paused === true')
    seek.press('Home')
    seek.press('ArrowRight')
    seek.press('Tab')
    page.wait_for_function('Math.abs(document.querySelector("audio").currentTime - 1) < .05', timeout=5000)
    page.reload()
    expect(dock.locator('.hs-now-title')).to_have_text('First local')
    expect(dock.get_by_role('button', name='Play', exact=True)).to_be_enabled()
    expect(page.locator('audio')).to_have_count(0)
    dock.get_by_role('button', name='Play', exact=True).click()
    page.wait_for_function('document.querySelector("audio")?.currentTime >= 1')
    page.get_by_role('link', name='Playlists', exact=True).click()
    expect(page.get_by_role('heading', name='Playlists', exact=True)).to_be_visible()
    expect(dock.locator('.hs-now-title')).to_have_text('First YouTube')
    remote['end_at'] = monotonic()
    remote['end'] = {'video_id': remote['id'], 'sequence': 1, 'playback_id': remote['playback_id']}
    push()
    expect(dock.locator('.hs-now-title')).to_have_text('Second local')
    page.wait_for_function('document.querySelector("audio")?.currentTime > 0')
    record_property('local_end_to_youtube_command_ms', round(remote['local_end_to_youtube_command_ms']))
    record_property('youtube_end_to_local_audible_ms', round(1000 * (monotonic() - remote['end_at'])))
    assert remote['commands'] == [('stop', 'before-local'), ('stop', None), ('play', 'video-a'), ('stop', 'video-a')]
    dock.get_by_role('button', name='Next / skip').click()
    expect(dock.locator('.hs-now-title')).to_have_text('Second YouTube')


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_mixed_playlist_handoff_through_installed_extension(installed_bridge, tmp_path, monkeypatch, output_path):
    harness = installed_bridge
    base = harness.worker.evaluate('TC_CONFIG.appOrigin')
    page = harness.context.new_page()
    music = tmp_path / 'local-media'
    music.mkdir()
    recordings = {
        'A Local': '4068ba5d-9d37-4fed-880c-f4b9987274d3',
        'B Local': '4068ba5d-9d37-4fed-880c-f4b9987274d2',
    }
    by_reference = {reference: title for title, reference in recordings.items()}
    durations = {reference: 2 + index for index, reference in enumerate(recordings.values())}
    read_tags = local_audio_files.read_audio_tags

    def wav_tags(root, row, probe):
        tags = read_tags(root, row, probe)
        return {**tags, 'duration': tags.get('duration') or _wav_duration(root, row)}

    monkeypatch.setattr(local_audio_files, 'read_audio_tags', wav_tags)
    fixture_acoustid(monkeypatch, {duration: reference for reference, duration in durations.items()})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': by_reference[reference], 'length': durations[reference] * 1000,
        'artist-credit': [{'name': 'Local artist'}],
    })
    for title, reference in recordings.items():
        (music / f'{title}.wav').write_bytes(audio_fixture(durations[reference]))
    video = 'remote-song'
    track = harness.store.tracks.upsert_track(video, 'Remote song', 'Remote artist', '', 30, 1)
    playlist = harness.store.playlists.upsert_playlist(harness.main, 'PLMIXED', 'Remote playlist', 1, 'test', 1)
    harness.store.playlists.set_playlist_tracks(playlist, [track])
    page.goto(f'{base}/setup?tab=local-music')
    page.get_by_label('Music folder', exact=True).fill(str(music))
    page.get_by_role('button', name='Scan folder').click()
    expect(page.get_by_text('Folder scanned.', exact=True)).to_be_visible()
    connect_acoustid(page)
    open_local_tracks(page)
    for title in recordings:
        expect(page.get_by_role('table').get_by_role('link', name=title, exact=True)).to_be_visible(timeout=10_000)

    remote = _music(harness, '?playing=true&v=prior&audible=true')
    remote.route('https://music.youtube.com/fixture.wav', lambda route: route.continue_(
        url='https://music.youtube.com/fixture.wav?audible=true'))
    harness.eventually(lambda: (harness.bridge.now_playing or {}).get('video_id') == 'prior')
    sources = {harness.store.tracks.recording_detail(row['recording_id'])['title']: row
               for row in harness.store.tracks.local_sources.local_playback_sources()}
    remote_track = harness.store.tracks.track_detail(video)
    selected = [sources['A Local'], remote_track, sources['B Local']]
    created = page.request.post(f'{base}/api/music/playlists', data={'name': 'Mixed extension test',
        'tracks': [{'track_id': row['recording_id'], 'source_id': row['id']} for row in selected]})
    assert created.ok, created.text()
    page.goto(base + created.json()['href'])
    expect(page.get_by_role('heading', name='Mixed extension test', exact=True)).to_be_visible()
    dock = page.locator('.global-now-playing')
    page.locator('#playlist-track-body .pl-play').first.click()
    expect(dock.locator('.hs-now-title')).to_have_text('A Local')
    page.wait_for_function('document.querySelector("audio")?.paused === false')
    assert remote.locator('video').evaluate('(video) => video.paused')
    remote.wait_for_url(f'**/watch?v={video}&tcPlayback=*', timeout=20000)
    remote.wait_for_function('!document.querySelector("video").paused', timeout=15000)
    _sample(harness, remote)
    # The saved queue calls this "Remote song", while the actual Music
    # fixture reports "First song". Now Playing must show Music's metadata.
    assert remote.evaluate('fixture.title') == 'First song'
    expect(dock.locator('.hs-now-title')).to_have_text('First song', timeout=15000)
    assert page.locator('audio').evaluate('(audio) => audio.paused')
    harness.eventually(
        lambda: page.evaluate('''video => {
            const playback = window.playbackController.state();
            return playback?.entry.videoId === video && !playback.paused && !playback.starting;
        }''', video),
        lambda: f'YouTube entry did not start: {page.evaluate("window.playbackController.state()")!r}; '
                f'playing={harness.bridge.now_playing!r}')
    assert page.evaluate('window.playbackController.state().entry.recordingId') == remote_track['recording_id']
    remote.evaluate('''async () => {
        const video = document.querySelector('video');
        video.loop = false;
        window.mixedSensorEnd = [];
        window.addEventListener('message', event => {
            if (event.data?.__tcPlayer?.kind === 'ended') window.mixedSensorEnd.push(event.data.__tcPlayer);
        });
        video.addEventListener('ended', () => { window.mixedNativeEnd = true; }, { once: true });
        if (Number.isFinite(video.duration) && video.duration > 1) video.currentTime = video.duration - 0.5;
        video.playbackRate = 4;
        await video.play();
    }''')
    remote.wait_for_function('window.mixedNativeEnd === true')
    harness.eventually(lambda: (harness.bridge.last_track_end or {}).get('video_id') == video,
                       lambda: f'native end did not reach the bridge: {remote.evaluate("window.mixedSensorEnd")!r}; '
                               f'playing={harness.bridge.now_playing!r}; end={harness.bridge.last_track_end!r}')
    expect(dock.locator('.hs-now-title')).to_have_text('B Local', timeout=15000)
    page.wait_for_function('document.querySelector("audio")?.paused === false')
    assert remote.locator('video').evaluate('(video) => video.paused')
    page.wait_for_function('window.playbackController.state()?.entry === undefined', timeout=10000)
    harness.eventually(lambda: len(harness.store.history.play_events_since(0)) >= 4)
    events = harness.store.history.play_events_since(0)
    local = [event for event in events if event['video_id'] is None]
    assert len(local) == 2 and all(event['account_id'] is None for event in local), json.dumps(events)
    videos = [event for event in events if event['video_id'] == video]
    assert len(videos) == 1 and videos[0]['account_id'] == harness.brand

    first_url = remote.url
    page.evaluate('''video => {
        const entry = {source: 'youtube', videoId: video};
        void window.playbackController.play([entry, entry]);
    }''', video)
    remote.wait_for_url(lambda url: url != first_url and f'watch?v={video}&tcPlayback=' in url)
    _sample(harness, remote)
    page.wait_for_function("window.playbackController.state()?.index === 0 && "
                           "window.playbackController.state().paused === false")
    skipped_url = remote.url
    skipped = harness.bridge.now_playing['playback_id']
    # The queue repeats this song, so YouTube's native Next stays on the same
    # video. Next is one extension command: no second Play navigation and no
    # acknowledgement is required of the extension.
    remote.evaluate("(video) => { fixture.nextVideoIds = [video]; }", video)
    page.evaluate("() => { void window.playbackController.command('next'); }")
    try:
        harness.eventually(lambda: remote.evaluate('fixture.clicks') == ['next'])
    finally:
        evidence = Path(output_path)
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / 'duplicate-next-observation.json').write_text(json.dumps({
            'before_url': skipped_url, 'after_url': remote.url,
            'before_playback_id': skipped, 'now_playing': harness.bridge.now_playing,
            'controller': page.evaluate('window.playbackController.state()'),
            'music': remote.evaluate('''() => ({video: fixture.videoId,
                clicks: fixture.clicks, paused: document.querySelector('video').paused})'''),
            'retained_next': harness.worker.evaluate("chrome.storage.local.get('next-intent')"),
        }, indent=2, default=str))
    _sample(harness, remote)
    assert remote.url == skipped_url, 'Next must not navigate the Music tab again'
    assert remote.evaluate('fixture.videoId') == video
    assert not remote.locator('video').evaluate('(video) => video.paused')
    assert page.evaluate('window.playbackController.state().entry.videoId') == video
    remote.close()
    page.close()
