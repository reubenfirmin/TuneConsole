"""Playback observations must never turn missing telemetry into a pause command."""
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest


pytestmark = pytest.mark.browser
CONTROLLER = Path('src/yt_playlist/web/static/playback-controller.js')


@pytest.fixture
def youtube_player(page):
    remote = {'started': False, 'sequence': 0, 'playing': None, 'last_end': None,
              'commands': [], 'controls': [], 'gap': False, 'playback_id': 'current-playback'}

    def respond(route):
        path = route.request.url.partition('http://localhost:18772')[2]
        if path == '/':
            route.fulfill(content_type='text/html', body='<title>Playback observation check</title>')
        elif path == '/play':
            remote['started'] = True
            remote['commands'].append('play')
            route.fulfill(json={'ok': True, 'playback_id': 'current-playback'})
        elif path == '/bridge/track-end':
            remote['sequence'] += 1
            playing = remote['playing'] if remote['started'] and not remote['gap'] else None
            route.fulfill(json={'connected': not remote['gap'], 'seen_at': remote.get('seen_at', remote['sequence']),
                                'playing': playing, 'last_end': remote['last_end'],
                                'uncertain_end': remote.get('uncertain_end')})
        elif path == '/home/tv/takeover':
            remote['commands'].append('pause')
            route.fulfill(json={'ok': True})
        elif path.startswith(('/now-playing/toggle?', '/now-playing/seek?')):
            data = parse_qs(urlsplit(path).query)
            remote['controls'].append(data)
            route.fulfill(json={'ok': True, 'position': float(data.get('position', [0])[0])})
        else:
            route.fulfill(json={'connected': True, 'now_playing': remote['playing']})

    page.route('http://localhost:18772/**', respond)
    page.goto('http://localhost:18772/')
    page.add_script_tag(content=CONTROLLER.read_text())
    remote['playing'] = {'video_id': 'first-song', 'playback_id': remote['playback_id'],
                         'paused': False, 'output_ready': True, 'position': 12}
    return remote


def start(page):
    page.evaluate('''() => {
      window.playbackStarted = false;
      window.playbackDispatched = false;
      const started = () => {
        if (!window.playbackController.state()?.starting) window.playbackStarted = true;
      };
      window.addEventListener('playback-state', started);
      window.playbackController.play([
        {source: 'youtube', videoId: 'first-song', title: 'First song'},
        {source: 'youtube', videoId: 'next-song', title: 'Next song'},
      ]).then(() => { window.playbackDispatched = true; started(); });
    }''')


def test_media_session_uses_actual_youtube_metadata_when_saved_queue_lags(youtube_player, page):
    start(page)
    page.wait_for_function('window.playbackStarted')
    page.evaluate('''() => {
      window.playbackStatus = {snapshot: {connected: true, now_playing: {
        video_id: 'actual-song', title: 'Actual title', artist: 'Actual artist', paused: false
      }}};
    }''')
    actual = page.evaluate('window.playbackController.mediaState()')
    assert actual['video_id'] == 'actual-song'
    assert actual['title'] == 'Actual title' and actual['artist'] == 'Actual artist'
    assert page.evaluate('window.playbackController.state().entry.videoId') == 'first-song'


@pytest.mark.parametrize('action', ['play', 'pause'])
def test_heartbeat_during_control_preserves_the_requested_action(youtube_player, page, action):
    start(page)
    page.wait_for_function('window.playbackStarted')
    if action == 'play':
        page.evaluate("() => window.playbackController.command('pause')")
    page.evaluate('''action => {
      const fetch = window.fetch;
      window.fetch = async (...args) => {
        if (String(args[0]).includes('/now-playing/toggle?'))
          await new Promise(resolve => { window.releaseControl = resolve; });
        return fetch(...args);
      };
      window.controlDone = false;
      void window.playbackController.command(action).then(() => { window.controlDone = true; });
    }''', action)
    page.wait_for_function('window.releaseControl !== undefined')
    old_presence = {**youtube_player['playing'], 'paused': action == 'play', 'snapshot_age': 0}
    page.evaluate('''playing => window.playbackController.observeYouTube(
      {connected: true, now_playing: playing}, performance.now())''', old_presence)
    assert page.evaluate('window.playbackController.state().pauseRequested') is (action == 'pause')
    page.evaluate('window.releaseControl()')
    page.wait_for_function('window.controlDone')
    state = page.evaluate('window.playbackController.state()')
    assert state['paused'] is (action == 'pause')
    assert state['pauseRequested'] is (action == 'pause')


def test_navigation_during_youtube_start_retains_identity_for_alternate_completion(youtube_player, page):
    # /play has acknowledged the request, but its output has not appeared yet.
    # The next document must still recognize a substituted video's terminal
    # presence as belonging to this queue entry.
    youtube_player['playing'] = {'video_id': 'prior-song', 'playback_id': 'prior-playback',
                                 'paused': False, 'output_ready': True}
    first = {'source': 'youtube', 'videoId': 'first-song', 'playlistId': 1, 'occurrenceId': 11,
             'radio': {'episode_id': 'episode'}}
    second = {'source': 'youtube', 'videoId': 'next-song', 'playlistId': 1, 'occurrenceId': 12,
              'radio': {'episode_id': 'episode'}}
    continued, observed = [], []

    def resolve(route):
        occurrence = int(urlsplit(route.request.url).path.rsplit('/', 1)[1])
        route.fulfill(json={'entry': first if occurrence == 11 else second})

    def continuation(route):
        continued.append(route.request.post_data_json)
        route.fulfill(json={'ok': True, 'episode_id': 'episode', 'active': True, 'entries': [second]})

    def playing(route):
        observed.append(route.request.post_data_json)
        route.fulfill(json={'ok': True})

    page.route('**/playback/playlist/1/*', resolve)
    page.route('**/radio/continue', continuation)
    page.route('**/radio/playing', playing)
    page.evaluate('entry => { void window.playbackController.play([entry]); }', first)
    page.wait_for_function('''() => {
        const saved = JSON.parse(localStorage.getItem('tuneconsole.playback.queue'));
        return saved?.playbackId === 'current-playback' && window.playbackController.state()?.starting;
    }''')
    page.reload()
    page.add_script_tag(content=CONTROLLER.read_text())
    saved = page.evaluate('JSON.parse(localStorage.getItem("tuneconsole.playback.queue"))')
    assert saved['index'] == 0 and saved['playbackId'] == 'current-playback'

    def successor(route):
        youtube_player['commands'].append('play')
        youtube_player['playing'] = {'video_id': 'next-song', 'playback_id': 'next-playback',
                                     'paused': False, 'output_ready': True}
        route.fulfill(json={'ok': True, 'playback_id': 'next-playback'})

    page.route('**/play', successor)
    page.evaluate('''() => window.playbackController.observeYouTube({connected: true,
        now_playing: {video_id: 'alternate-first-song', playback_id: 'current-playback',
                      ended: true, paused: true, output_ready: false, snapshot_age: 0}},
        performance.now())''')
    page.wait_for_function('window.playbackController.state()?.index === 1 && !window.playbackController.state().starting')
    assert not page.evaluate('window.playbackController.state().paused')
    assert youtube_player['commands'] == ['play', 'play']
    assert continued == [{'episode_id': 'episode', 'occurrence_id': 11}]
    assert observed == [{'episode_id': 'episode', 'occurrence_id': 12}]


def test_terminal_presence_during_same_page_start_continues_radio(youtube_player, page):
    # The extension may report a verified completion even if the browser
    # missed the earlier ready heartbeat. A matching token still identifies
    # the ended occurrence while the controller waits for startup.
    youtube_player['playing'] = {'video_id': 'prior-song', 'playback_id': 'prior-playback',
                                 'paused': False, 'output_ready': True}
    first = {'source': 'youtube', 'videoId': 'first-song', 'playlistId': 1, 'occurrenceId': 11,
             'radio': {'episode_id': 'episode'}}
    second = {'source': 'youtube', 'videoId': 'next-song', 'playlistId': 1, 'occurrenceId': 12,
              'radio': {'episode_id': 'episode'}}
    continued, observed = [], []

    def resolve(route):
        occurrence = int(urlsplit(route.request.url).path.rsplit('/', 1)[1])
        route.fulfill(json={'entry': first if occurrence == 11 else second})

    def continuation(route):
        continued.append(route.request.post_data_json)
        route.fulfill(json={'ok': True, 'episode_id': 'episode', 'active': True, 'entries': [second]})

    def playing(route):
        observed.append(route.request.post_data_json)
        route.fulfill(json={'ok': True})

    def successor(route):
        youtube_player['commands'].append('play')
        youtube_player['playing'] = {'video_id': 'next-song', 'playback_id': 'next-playback',
                                     'paused': False, 'output_ready': True}
        route.fulfill(json={'ok': True, 'playback_id': 'next-playback'})

    page.route('**/playback/playlist/1/*', resolve)
    page.route('**/radio/continue', continuation)
    page.route('**/radio/playing', playing)
    page.evaluate('entry => { void window.playbackController.play([entry]); }', first)
    page.wait_for_function('window.playbackController.state()?.starting && '
                           'JSON.parse(localStorage.getItem("tuneconsole.playback.queue"))?.playbackId === "current-playback"')
    youtube_player['playing'] = {'video_id': 'alternate-first-song', 'playback_id': 'current-playback',
                                 'ended': True, 'paused': True, 'output_ready': False}
    page.route('**/play', successor)
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        return state?.index === 1 && !state.starting && !state.paused;
    }''', timeout=5000)
    assert continued == [{'episode_id': 'episode', 'occurrence_id': 11}]
    assert observed == [{'episode_id': 'episode', 'occurrence_id': 12}]


@pytest.mark.parametrize('reload_after_timeout', [False, True])
@pytest.mark.parametrize('explicit_pause', [False, True])
def test_matching_terminal_continues_radio_after_delayed_observation(
        youtube_player, page, explicit_pause, reload_after_timeout):
    page.clock.install()
    youtube_player['playing'] = {'video_id': 'prior-song', 'playback_id': 'prior-playback',
                                 'paused': False, 'output_ready': True}
    first = {'source': 'youtube', 'videoId': 'first-song', 'playlistId': 1, 'occurrenceId': 11,
             'radio': {'episode_id': 'episode'}}
    second = {'source': 'youtube', 'videoId': 'next-song', 'playlistId': 1, 'occurrenceId': 12,
              'radio': {'episode_id': 'episode'}}
    continued, observed = [], []

    def resolve(route):
        occurrence = int(urlsplit(route.request.url).path.rsplit('/', 1)[1])
        route.fulfill(json={'entry': first if occurrence == 11 else second})

    def continuation(route):
        continued.append(route.request.post_data_json)
        route.fulfill(json={'ok': True, 'episode_id': 'episode', 'active': True, 'entries': [second]})

    def playing(route):
        observed.append(route.request.post_data_json)
        route.fulfill(json={'ok': True})

    def successor(route):
        youtube_player['commands'].append('play')
        youtube_player['playing'] = {'video_id': 'next-song', 'playback_id': 'next-playback',
                                     'paused': False, 'output_ready': True}
        route.fulfill(json={'ok': True, 'playback_id': 'next-playback'})

    page.route('**/playback/playlist/1/*', resolve)
    page.route('**/radio/continue', continuation)
    page.route('**/radio/playing', playing)
    page.evaluate('entry => { void window.playbackController.play([entry]); }', first)
    page.wait_for_function('''() => {
        const saved = JSON.parse(localStorage.getItem('tuneconsole.playback.queue'));
        return saved?.playbackId === 'current-playback' && window.playbackController.state()?.starting;
    }''')
    youtube_player['gap'] = True
    page.clock.run_for(32000)
    assert not page.evaluate('window.playbackController.state()?.failed')
    assert youtube_player['commands'] == ['play']
    assert observed == []
    if explicit_pause:
        page.evaluate("async () => await window.playbackController.command('pause')")
    if reload_after_timeout:
        page.reload()
        page.add_script_tag(content=CONTROLLER.read_text())
        page.wait_for_function('window.playbackController.state()?.restored === true')
    youtube_player['gap'] = False
    youtube_player['playing'] = {'video_id': 'alternate-first-song', 'playback_id': 'current-playback',
                                 'ended': True, 'paused': True, 'output_ready': False}
    page.route('**/play', successor)
    page.evaluate('''() => window.playbackController.observeYouTube({connected: true,
        now_playing: {video_id: 'alternate-first-song', playback_id: 'current-playback',
                      ended: true, paused: true, output_ready: false, snapshot_age: 0}},
        performance.now())''')
    page.wait_for_function('window.playbackController.state()?.index === 1')
    state = page.evaluate('window.playbackController.state()')
    assert state['paused'] is explicit_pause and state['pauseRequested'] is explicit_pause
    assert continued == [{'episode_id': 'episode', 'occurrence_id': 11}]
    if explicit_pause:
        assert youtube_player['commands'].count('play') == 1
        assert observed == []
    else:
        page.wait_for_function('window.playbackController.state()?.starting === false')
        assert youtube_player['commands'] == (['play', 'play'] if reload_after_timeout else
                                              ['play', 'pause', 'play'])
        assert observed == [{'episode_id': 'episode', 'occurrence_id': 12}]


@pytest.mark.parametrize('reload_before_retry', [False, True])
def test_radio_playback_report_recovers_after_lost_reply(youtube_player, page, reload_before_retry):
    first = {'source': 'youtube', 'videoId': 'first-song', 'playlistId': 1, 'occurrenceId': 11,
             'radio': {'episode_id': 'episode'}}
    reports = []

    def resolve(route):
        route.fulfill(json={'entry': first})

    def playing(route):
        reports.append(route.request.post_data_json)
        if len(reports) == 1:
            route.fulfill(status=503, json={'ok': False})
        else:
            route.fulfill(json={'ok': True})

    page.route('**/playback/playlist/1/*', resolve)
    page.route('**/radio/playing', playing)
    with page.expect_response('**/radio/playing'):
        page.evaluate('entry => { void window.playbackController.play([entry]); }', first)
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        return state?.entry.occurrenceId === 11 && !state.starting && !state.paused;
    }''')
    if reload_before_retry:
        page.reload()
        page.add_script_tag(content=CONTROLLER.read_text())
        with page.expect_response('**/radio/playing', timeout=5000):
            page.evaluate('''() => window.playbackController.observeYouTube({connected: true,
                now_playing: {video_id: 'first-song', playback_id: 'current-playback',
                              paused: false, output_ready: true, snapshot_age: 0}}, performance.now())''')
    else:
        page.wait_for_event('response', predicate=lambda response:
                            urlsplit(response.url).path == '/radio/playing', timeout=5000)
    assert reports[:2] == [{'episode_id': 'episode', 'occurrence_id': 11}] * 2


def test_radio_playback_report_does_not_retry_old_position_after_continuation(youtube_player, page):
    page.clock.install()
    first = {'source': 'youtube', 'videoId': 'first-song', 'playlistId': 1, 'occurrenceId': 11,
             'radio': {'episode_id': 'episode'}}
    second = {'source': 'youtube', 'videoId': 'next-song', 'playlistId': 1, 'occurrenceId': 12,
              'radio': {'episode_id': 'episode'}}
    reports = []

    def resolve(route):
        occurrence = int(urlsplit(route.request.url).path.rsplit('/', 1)[1])
        route.fulfill(json={'entry': first if occurrence == 11 else second})

    def playing(route):
        reports.append(route.request.post_data_json)
        route.fulfill(status=503, json={'ok': False}) if len(reports) == 1 else route.fulfill(json={'ok': True})

    def successor(route):
        youtube_player['playing'] = {'video_id': 'next-song', 'playback_id': 'next-playback',
                                     'paused': False, 'output_ready': True}
        route.fulfill(json={'ok': True, 'playback_id': 'next-playback'})

    page.route('**/playback/playlist/1/*', resolve)
    page.route('**/radio/playing', playing)
    page.route('**/radio/continue', lambda route: route.fulfill(json={
        'ok': True, 'episode_id': 'episode', 'active': True, 'entries': [second]}))
    with page.expect_response('**/radio/playing'):
        page.evaluate('entry => { void window.playbackController.play([entry]); }', first)
    page.wait_for_function('window.playbackController.state()?.starting === false')
    page.route('**/play', successor)
    page.evaluate('''() => window.playbackController.observeYouTube({connected: true,
        now_playing: {video_id: 'first-song', playback_id: 'current-playback',
                      ended: true, paused: true, output_ready: false, snapshot_age: 0}},
        performance.now())''')
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        return state?.entry.occurrenceId === 12 && !state.starting && !state.paused;
    }''')
    page.clock.run_for(4000)
    assert reports == [{'episode_id': 'episode', 'occurrence_id': 11},
                       {'episode_id': 'episode', 'occurrence_id': 12}]


def test_running_extension_without_playback_token_confirms_fresh_output(youtube_player, page):
    youtube_player['playing']['playback_id'] = None
    start(page)
    page.wait_for_function('window.playbackStarted', timeout=5000)
    state = page.evaluate('window.playbackController.state()')
    assert not state['starting'] and not state['paused'] and not state.get('failed')
    assert youtube_player['commands'] == ['play']
    youtube_player['last_end'] = {'video_id': 'first-song', 'playback_id': 'current-playback', 'sequence': 1}
    youtube_player['playing']['video_id'] = 'next-song'
    page.wait_for_function('window.playbackController.state()?.index === 1 && !window.playbackController.state().starting')
    assert youtube_player['commands'] == ['play', 'pause', 'play']


@pytest.mark.parametrize('presence,paused', [
    ({'paused': True, 'ended': True}, False),
    ({'paused': True, 'output_ready': False}, False),
    ({'paused': True, 'ended': False}, True),
])
def test_completion_does_not_set_the_users_pause_intent(youtube_player, page, presence, paused):
    start(page)
    page.wait_for_function('window.playbackStarted')
    playing = {**youtube_player['playing'], 'snapshot_age': 0, **presence}
    if presence.get('ended'):
        youtube_player['playing']['video_id'] = 'next-song'
    page.evaluate('''playing => window.playbackController.observeYouTube(
      {connected: true, now_playing: playing}, performance.now())''', playing)
    assert page.evaluate('window.playbackController.state().pauseRequested') is paused
    if presence.get('ended'):
        state = page.evaluate('window.playbackController.state()')
        assert state['index'] == 1 and not state['paused'] and not state['failed']
        assert youtube_player['commands'] == ['play', 'pause', 'play']


@pytest.mark.parametrize('channel,invalid', [
    ('status', {'video_id': 'other-song', 'playback_id': None}),
    ('status', {'video_id': 'other-song', 'playback_id': 'old-playback'}),
    ('status', {'playback_id': 'old-playback'}),
    ('status', {'snapshot_age': 20}),
    ('poll', {'video_id': 'other-song', 'playback_id': None}),
    ('poll', {'video_id': 'other-song', 'playback_id': 'old-playback'}),
    ('poll', {'playback_id': 'old-playback'}),
    ('poll', {'ended': False}),
    ('poll', {'seen_at': 0}),
])
def test_unrelated_or_stale_presence_never_completes_the_current_song(youtube_player, page, channel, invalid):
    page.clock.install()
    start(page)
    page.wait_for_function('window.playbackStarted')
    playing = {**youtube_player['playing'], 'ended': True, 'paused': True,
               'output_ready': False, 'snapshot_age': 0, **invalid}
    if channel == 'status':
        page.evaluate('''playing => { void window.playbackController.observeYouTube(
            {connected: true, now_playing: playing}, performance.now()); }''', playing)
    else:
        youtube_player['playing'] = playing
        if 'seen_at' in invalid:
            youtube_player['seen_at'] = invalid['seen_at']
    page.clock.run_for(1000)
    assert page.evaluate('window.playbackController.state().index') == 0
    assert youtube_player['commands'] == ['play']


@pytest.mark.parametrize('pause_before_presence', [True, False])
def test_explicit_pause_survives_a_later_completion(youtube_player, page, pause_before_presence):
    start(page)
    page.wait_for_function('window.playbackStarted')
    if pause_before_presence:
        page.evaluate("() => window.playbackController.command('pause')")
    playing = {**youtube_player['playing'], 'paused': True, 'ended': False, 'snapshot_age': 0}
    page.evaluate('''playing => window.playbackController.observeYouTube(
        {connected: true, now_playing: playing}, performance.now())''', playing)
    if not pause_before_presence:
        page.evaluate("() => window.playbackController.command('pause')")
    page.evaluate('''playing => window.playbackController.observeYouTube(
        {connected: true, now_playing: {...playing, ended: true}}, performance.now())''', playing)
    state = page.evaluate('window.playbackController.state()')
    assert state['index'] == 1 and state['paused'] and state['pauseRequested']
    assert youtube_player['commands'] == ['play', 'pause']


def test_heartbeat_gap_does_not_pause_confirmed_audio_and_observation_recovers(youtube_player, page):
    page.clock.install()
    start(page)
    page.wait_for_function('window.playbackStarted')
    youtube_player['gap'] = True
    page.clock.run_for(11000)
    assert youtube_player['commands'] == ['play']
    assert not page.evaluate('window.playbackController.state().failed')
    youtube_player['gap'] = False
    youtube_player['last_end'] = {'video_id': 'first-song', 'playback_id': 'current-playback', 'sequence': 1}
    youtube_player['playing'] = {'video_id': 'next-song', 'playback_id': 'current-playback',
                                'paused': False, 'output_ready': True}
    page.clock.run_for(1000)
    page.wait_for_function('window.playbackController.state()?.index === 1')


@pytest.mark.parametrize('unconfirmed', ['different_token', 'different_song', 'muted', 'output_not_ready'])
def test_missing_confirmation_releases_command_queue_without_replaying_or_pausing_audio(youtube_player, page, unconfirmed):
    page.clock.install()
    youtube_player['playing'].update({
        'different_token': {'playback_id': 'another-playback'},
        'different_song': {'video_id': 'another-song', 'playback_id': None},
        'muted': {'muted': True, 'playback_id': None},
        'output_not_ready': {'output_ready': False, 'playback_id': None},
    }[unconfirmed])
    # Start the confirmation deadline after /play has actually been issued.
    # Advancing the fake clock before its response can instead cancel launch.
    with page.expect_response('**/play'):
        start(page)
    page.wait_for_function('window.playbackController.state()?.starting')
    page.clock.run_for(32000)
    page.wait_for_function('window.playbackDispatched')
    state = page.evaluate('window.playbackController.state()')
    assert not state['failed'] and state['starting']
    assert youtube_player['commands'] == ['play']


def unplayable_radio(youtube_player, page, *, missing_source=False, unrelated=False, failure='media_unsupported'):
    page.clock.install()
    youtube_player['logs'] = []
    page.on('console', lambda message: youtube_player['logs'].append(message.text))
    page.on('requestfailed', lambda request: youtube_player['logs'].append((request.url, request.failure)))
    page.evaluate('''() => {
      const fetch = window.fetch;
      window.fetch = async (...args) => {
        const response = await fetch(...args);
        if (String(args[0]).includes('/bridge/track-end')) {
          const sample = await response.clone().json();
          if (sample.playing?.video_id === 'first-song') window.__unplayableObserved = true;
        }
        return response;
      };
    }''')
    youtube_player['playing']['output_ready'] = False
    requests, observed = [], []
    successor = {'source': 'youtube', 'videoId': 'next-song', 'playlistId': 1, 'occurrenceId': 12,
                 'radio': {'episode_id': 'episode'}, 'title': 'Next song'}

    def playback_entry(route):
        video = 'first-song' if route.request.url.split('?', 1)[0].endswith('/11') else 'next-song'
        if video == 'first-song' and missing_source:
            route.fulfill(json={'entry': None})
            return
        route.fulfill(json={'entry': {'source': 'youtube', 'videoId': video,
                                      'playlistId': 1, 'occurrenceId': 11 if video == 'first-song' else 12,
                                      'radio': {'episode_id': 'episode'}, 'title': video}})

    def launch(route):
        video = 'next-song' if 'next-song' in route.request.post_data_json['url'] else 'first-song'
        youtube_player['started'] = True
        youtube_player['commands'].append(video)
        youtube_player['playing'] = {
            'video_id': video, 'playback_id': 'another-playback' if unrelated else video + '-playback',
            'paused': False, 'output_ready': video == 'next-song',
            'playback_failure': failure if video == 'first-song' else None,
        }
        route.fulfill(json={'ok': True, 'playback_id': video + '-playback'})

    def continuation(route):
        requests.append(route.request.post_data_json)
        route.fulfill(json={'ok': True, 'episode_id': 'episode', 'entries': [successor]})

    def playing(route):
        observed.append(route.request.post_data_json)
        route.fulfill(json={'ok': True})

    page.route('**/playback/playlist/**', playback_entry)
    page.route('**/play', launch)
    page.route('**/radio/continue', continuation)
    page.route('**/radio/playing', playing)
    with page.expect_response('**/playback/playlist/**' if missing_source else '**/play'):
        page.evaluate('''() => {
          window.playbackStarted = false;
          window.playbackController.play([
            {source: 'youtube', videoId: 'first-song', playlistId: 1, occurrenceId: 11,
              radio: {episode_id: 'episode'}},
            {source: 'youtube', videoId: 'next-song', playlistId: 1, occurrenceId: 12,
              radio: {episode_id: 'episode'}},
          ]).then(() => { window.playbackStarted = true; });
        }''')
    return requests, observed


@pytest.mark.parametrize('missing_source', [False, True], ids=['unsupported-media', 'source-unavailable'])
def test_on_air_skips_unplayable_youtube_output_and_continues(youtube_player, page, missing_source):
    """An unusable occurrence asks Radio for its successor without claiming a listen."""
    requests, observed = unplayable_radio(youtube_player, page, missing_source=missing_source)
    if not missing_source:
        page.wait_for_function('window.__unplayableObserved')
        # A verified media failure continues immediately. Advancing the fake
        # clock here could instead expire the successor's in-flight HTTP read.
    page.wait_for_function('window.playbackStarted')
    page.wait_for_function('window.playbackController.state()?.index === 1 && '
                           '!window.playbackController.state().starting')
    state = page.evaluate('window.playbackController.state()')
    assert state['index'] == 1 and not state['failed'] and not state['paused'], youtube_player['logs']
    assert youtube_player['commands'] == (['next-song'] if missing_source else ['first-song', 'next-song'])
    assert requests == [{'episode_id': 'episode', 'occurrence_id': 11, 'unplayed': True,
                         'unplayed_reason': 'Radio occurrence has no playable source'
                         if missing_source else 'media_unsupported'}]
    page.wait_for_function('window.playbackController.state().entry.videoId === "next-song"')
    assert observed == [{'episode_id': 'episode', 'occurrence_id': 12}]


@pytest.mark.parametrize('interruption', ['pause', 'stop', 'unrelated-playback'])
def test_unplayable_radio_does_not_override_pause_stop_or_unrelated_playback(youtube_player, page, interruption):
    requests, observed = unplayable_radio(youtube_player, page,
        unrelated=interruption == 'unrelated-playback', failure=None)
    page.wait_for_function('window.__unplayableObserved')
    if interruption != 'unrelated-playback':
        page.evaluate('''action => { void (action === 'stop' ? window.playbackController.stop() :
          window.playbackController.command('pause')); }''', interruption)
    # The listener acts before the verified failure arrives. A failure already
    # observed is handled immediately; there is no startup deadline to await.
    youtube_player['playing']['playback_failure'] = 'media_unsupported'
    page.clock.fast_forward(32000)
    page.wait_for_function('window.playbackStarted')
    assert not requests and not observed
    assert 'next-song' not in youtube_player['commands']


def test_unplayed_radio_retry_retains_skip_intent_after_navigation(youtube_player, page):
    requests, observed = unplayable_radio(youtube_player, page)
    page.route('**/radio/continue', lambda route: route.fulfill(status=503))
    page.wait_for_function('window.__unplayableObserved')
    for _ in range(6):
        page.clock.run_for(1000)
        if page.evaluate('window.playbackController.state()?.continuationPending'):
            break
    page.wait_for_function('window.playbackStarted')
    saved = page.evaluate('JSON.parse(localStorage.getItem("tuneconsole.playback.queue"))')
    assert saved['continuationPending'] and saved['unplayed'] and not saved['pauseRequested'], youtube_player['logs']
    page.unroute('**/radio/continue')

    def continuation(route):
        requests.append(route.request.post_data_json)
        route.fulfill(json={'ok': True, 'entries': [
            {'source': 'youtube', 'videoId': 'next-song', 'playlistId': 1, 'occurrenceId': 12,
             'radio': {'episode_id': 'episode'}}]})

    page.route('**/radio/continue', continuation)
    with page.expect_response('**/radio/playing'):
        page.reload()
        page.add_script_tag(content=CONTROLLER.read_text())
        page.clock.run_for(2000)
        page.wait_for_function('window.playbackController.state()?.index === 1 && !window.playbackController.state().starting')
    assert requests == [{'episode_id': 'episode', 'occurrence_id': 11, 'unplayed': True,
                         'unplayed_reason': 'media_unsupported'}]
    assert observed == [{'episode_id': 'episode', 'occurrence_id': 12}]
    assert youtube_player['commands'] == ['first-song', 'next-song']


def test_missing_output_confirmation_does_not_skip_a_playing_song(youtube_player, page):
    requests, observed = unplayable_radio(youtube_player, page, failure=None)
    page.wait_for_function('window.__unplayableObserved')
    youtube_player['playing']['position'] = 30.46
    page.clock.fast_forward(32000)
    page.wait_for_function('window.playbackStarted')
    assert not requests and not observed
    assert youtube_player['commands'] == ['first-song']
    assert page.evaluate('window.playbackController.state().entry.videoId') == 'first-song'


def test_lagging_confirmation_recovers_without_skipping_or_claiming_an_unplayed_song(youtube_player, page):
    requests, observed = unplayable_radio(youtube_player, page, failure=None)
    page.wait_for_function('window.__unplayableObserved')
    youtube_player['playing'].update(output_ready=True, position=4)
    page.clock.run_for(200)
    page.wait_for_function('window.playbackStarted')
    state = page.evaluate('window.playbackController.state()')
    assert state['entry']['videoId'] == 'first-song' and not state['paused'] and not state['failed']
    assert not requests
    assert observed == [{'episode_id': 'episode', 'occurrence_id': 11}]
    assert youtube_player['commands'] == ['first-song']


def test_playing_confirmation_before_startup_deadline_keeps_the_same_occurrence(youtube_player, page):
    requests, observed = unplayable_radio(youtube_player, page, failure=None)
    page.wait_for_function('window.__unplayableObserved')
    # Match the live report: output is confirmed at about 21 seconds, before
    # the old 30-second timeout would have skipped the song.
    page.clock.fast_forward(21000)
    youtube_player['playing'].update(output_ready=True, position=21.45)
    page.clock.run_for(200)
    page.wait_for_function('window.playbackStarted')
    page.wait_for_function('window.playbackController.state()?.paused === false')
    page.clock.fast_forward(11000)
    state = page.evaluate('window.playbackController.state()')
    assert state['entry']['occurrenceId'] == 11 and state['index'] == 0
    assert not state['failed'] and not state['paused'] and not state['starting']
    assert observed == [{'episode_id': 'episode', 'occurrence_id': 11}]
    assert not requests and youtube_player['commands'] == ['first-song']


@pytest.mark.parametrize('reason', [None, 'startup_timeout'])
def test_restored_unverified_skip_waits_for_the_actual_song(youtube_player, page, reason):
    requests, observed = unplayable_radio(youtube_player, page, failure=None)
    page.wait_for_function('window.__unplayableObserved')
    page.clock.fast_forward(32000)
    page.wait_for_function('window.playbackStarted')
    page.evaluate('''reason => {
      const key = 'tuneconsole.playback.queue';
      const saved = JSON.parse(localStorage.getItem(key));
      Object.assign(saved, {unplayed: true, unplayedReason: reason, continuationPending: true, pauseRequested: false});
      localStorage.setItem(key, JSON.stringify(saved));
    }''', reason)
    page.reload()
    page.add_script_tag(content=CONTROLLER.read_text())
    page.clock.run_for(2000)
    assert not requests and youtube_player['commands'] == ['first-song']
    youtube_player['playing'].update(output_ready=True, position=34, snapshot_age=0)
    page.evaluate('''playing => window.playbackController.observeYouTube(
      {connected: true, now_playing: playing}, performance.now())''', youtube_player['playing'])
    page.wait_for_function('window.playbackController.state()?.paused === false')
    assert page.evaluate('window.playbackController.state().entry.occurrenceId') == 11
    assert observed == [{'episode_id': 'episode', 'occurrence_id': 11}]
    assert not requests and youtube_player['commands'] == ['first-song']


def test_late_confirmation_updates_radio_without_a_startup_deadline(youtube_player, page):
    requests, observed = unplayable_radio(youtube_player, page, failure=None)
    page.wait_for_function('window.__unplayableObserved')
    page.clock.fast_forward(32000)
    page.wait_for_function('window.playbackStarted')
    assert not page.evaluate('window.playbackController.state().failed')
    assert page.evaluate('window.playbackController.state().starting')
    youtube_player['playing'].update(output_ready=True, position=31)
    for invalid in ({'playback_id': 'another-playback'},
                    {'video_id': 'another-song', 'playback_id': 'another-playback'},
                    {'snapshot_age': 9}, {'output_ready': False}, {'muted': True},
                    {'tab_muted': True}, {'volume': 0}, {'paused': True}):
        page.evaluate('''({playing, invalid}) => window.playbackController.observeYouTube(
            {connected: true, now_playing: {...playing, snapshot_age: 0, ...invalid}}, performance.now())''',
            {'playing': youtube_player['playing'], 'invalid': invalid})
        assert not page.evaluate('window.playbackController.state().failed')
        assert page.evaluate('window.playbackController.state().starting')
        assert page.evaluate('window.playbackController.state().entry.videoId') == 'first-song'
        assert not observed
    page.evaluate('''playing => window.playbackController.observeYouTube(
        {connected: true, now_playing: {...playing, snapshot_age: 0}}, performance.now())''',
        youtube_player['playing'])
    page.clock.run_for(200)
    state = page.evaluate('window.playbackController.state()')
    assert not state['failed'] and not state['paused'] and not state['starting']
    assert state['entry']['videoId'] == 'first-song' and not requests
    assert observed == [{'episode_id': 'episode', 'occurrence_id': 11}]
    assert youtube_player['commands'] == ['first-song']
    # Repeated presence must not relaunch the song or report the occurrence twice.
    page.evaluate('''playing => window.playbackController.observeYouTube(
        {connected: true, now_playing: {...playing, snapshot_age: 0}}, performance.now())''',
        youtube_player['playing'])
    page.clock.run_for(200)
    assert observed == [{'episode_id': 'episode', 'occurrence_id': 11}]
    assert not requests and youtube_player['commands'] == ['first-song']
    # Recovery must restore the end observer, not just clear the failed display.
    youtube_player['last_end'] = {'video_id': 'first-song', 'playback_id': 'first-song-playback',
                                 'sequence': 1}
    page.clock.run_for(200)
    page.wait_for_function('window.playbackController.state()?.entry.occurrenceId === 12 && '
                           '!window.playbackController.state().starting')
    assert requests == [{'episode_id': 'episode', 'occurrence_id': 11}]
    assert observed == [{'episode_id': 'episode', 'occurrence_id': 11},
                        {'episode_id': 'episode', 'occurrence_id': 12}]
    assert youtube_player['commands'] == ['first-song', 'pause', 'next-song']


@pytest.mark.parametrize('interruption', ['pause', 'stop'])
def test_late_confirmation_after_timeout_does_not_override_listener_action(youtube_player, page, interruption):
    requests, observed = unplayable_radio(youtube_player, page, failure=None)
    page.wait_for_function('window.__unplayableObserved')
    page.clock.fast_forward(32000)
    page.wait_for_function('window.playbackStarted')
    page.evaluate('''action => action === 'stop' ? window.playbackController.stop() :
        window.playbackController.command('pause')''', interruption)
    youtube_player['playing'].update(output_ready=True, position=31)
    page.evaluate('''playing => window.playbackController.observeYouTube(
        {connected: true, now_playing: {...playing, snapshot_age: 0}}, performance.now())''',
        youtube_player['playing'])
    page.clock.run_for(200)
    state = page.evaluate('window.playbackController.state()')
    if interruption == 'stop':
        assert state is None
    else:
        assert state['paused'] and state['pauseRequested']
    assert not observed and not requests
    assert youtube_player['commands'].count('first-song') == 1
    assert 'next-song' not in youtube_player['commands']


@pytest.mark.parametrize('restored', [False, True], ids=['same-page', 'after-navigation'])
@pytest.mark.parametrize('channel', ['last_end', 'uncertain_end'])
def test_old_end_cannot_skip_native_successor_with_the_same_document_token(youtube_player, page, restored, channel):
    requests, observed = unplayable_radio(youtube_player, page, failure=None)
    page.wait_for_function('window.__unplayableObserved')
    youtube_player['playing']['output_ready'] = True
    page.clock.run_for(200)
    page.wait_for_function('window.playbackStarted')
    token = youtube_player['playing']['playback_id']
    successor = {'source': 'youtube', 'videoId': 'next-song', 'playlistId': 1, 'occurrenceId': 12,
                 'radio': {'episode_id': 'episode'}, 'title': 'Next song'}
    youtube_player['playing'] = {'video_id': 'next-song', 'playback_id': token, 'paused': False,
                                 'output_ready': True, 'queue_entry': successor, 'snapshot_age': 0}
    page.clock.run_for(200)
    page.wait_for_function('window.playbackController.state()?.entry.occurrenceId === 12')
    if restored:
        page.reload()
        page.add_script_tag(content=CONTROLLER.read_text())
        page.evaluate('''playing => window.playbackController.observeYouTube(
            {connected: true, now_playing: playing}, performance.now())''', youtube_player['playing'])
    youtube_player[channel] = {'video_id': 'first-song', 'playback_id': token, 'sequence': 100,
                               'seen_at': youtube_player['sequence']}
    page.clock.run_for(200)
    page.clock.fast_forward(9000)
    page.clock.run_for(200)
    state = page.evaluate('window.playbackController.state()')
    assert state['entry']['occurrenceId'] == 12 and not state['paused']
    assert not requests
    assert youtube_player['commands'] == ['first-song']


@pytest.mark.parametrize('channel', ['status', 'last_end'])
@pytest.mark.parametrize('delayed_reports', [0, 2], ids=['immediate', 'delayed-playing-report'])
def test_native_successor_starting_during_continuation_is_adopted_without_replay(
        youtube_player, page, channel, delayed_reports):
    requests, observed = unplayable_radio(youtube_player, page, failure=None)
    page.wait_for_function('window.__unplayableObserved')
    youtube_player['playing'].update(output_ready=True, playlist_ytm_id='PL-native')
    page.clock.run_for(200)
    page.wait_for_function('window.playbackStarted')
    token = youtube_player['playing']['playback_id']
    successor = {'source': 'youtube', 'videoId': 'next-song', 'playlistId': 1, 'occurrenceId': 12,
                 'radio': {'episode_id': 'episode'}, 'title': 'Next song'}
    pending = {}

    def observation(route):
        if pending:
            pending['reports'] -= 1
            if pending['reports'] < 0:
                youtube_player['playing'] = pending.pop('playing')
                pending.clear()
        youtube_player['sequence'] += 1
        route.fulfill(json={'connected': True, 'seen_at': youtube_player['sequence'],
                            'playing': youtube_player['playing'], 'last_end': youtube_player['last_end']})

    def continuation(route):
        requests.append(route.request.post_data_json)
        # Music advances while the app obtains its saved successor. The end
        # observation that started this request no longer describes playback.
        pending.update(reports=delayed_reports,
            playing={'video_id': 'next-song', 'playback_id': token,
                     'paused': False, 'output_ready': True, 'position': 2,
                     'queue_entry': successor, 'snapshot_age': 0})
        route.fulfill(json={'ok': True, 'episode_id': 'episode', 'entries': [successor]})

    page.route('**/radio/continue', continuation)
    page.route('**/bridge/track-end', observation)
    ended = {**youtube_player['playing'], 'ended': True, 'paused': True, 'output_ready': False,
             'snapshot_age': 0, 'sequence': 100}
    youtube_player['playing'] = ended
    if channel == 'status':
        page.evaluate('''playing => { void window.playbackController.observeYouTube(
            {connected: true, now_playing: playing}, performance.now()); }''', ended)
    else:
        youtube_player['last_end'] = ended
        page.clock.run_for(200)
    page.wait_for_function('window.playbackController.state()?.entry.occurrenceId === 12')
    page.wait_for_function('''() => !window.playbackController.state().starting &&
        !window.playbackController.state().paused''')
    state = page.evaluate('window.playbackController.state()')
    assert state['position'] == 2
    assert page.evaluate("JSON.parse(localStorage.getItem('tuneconsole.playback.queue')).playbackId") == token
    assert len(requests) == 1
    assert [item['occurrence_id'] for item in observed] == [11, 12]
    assert youtube_player['commands'] == ['first-song']


@pytest.mark.parametrize('channel', ['status', 'track-end'])
def test_saved_playlist_native_successor_keeps_recording_and_remaining_queue(youtube_player, page, channel):
    entries = [{'source': 'youtube', 'videoId': video, 'title': f'Song {index}',
                'recordingId': index + 1, 'sourceId': index + 21,
                'playlistId': 1, 'occurrenceId': index + 11}
               for index, video in enumerate(['first-song', 'next-song', 'last-song'])]
    page.route('**/playback/playlist/1/*', lambda route: route.fulfill(
        json={'entry': entries[int(urlsplit(route.request.url).path.rsplit('/', 1)[1]) - 11]}))
    page.evaluate('''entries => {
      window.playbackStarted = false;
      void window.playbackController.play(entries).then(() => { window.playbackStarted = true; });
    }''', entries)
    page.wait_for_function('window.playbackStarted')
    playing = {**youtube_player['playing'], 'video_id': 'next-song', 'position': 4,
               'snapshot_age': 0, 'queue_entry': {'playlistId': 1, 'occurrenceId': 12,
                                               'source': 'youtube', 'videoId': 'next-song'}}
    youtube_player['playing'] = playing
    if channel == 'status':
        page.evaluate('''playing => window.playbackController.observeYouTube(
            {connected: true, now_playing: playing}, performance.now())''', playing)
    else:
        page.clock.run_for(200)
    page.wait_for_function('window.playbackController.state()?.entry.occurrenceId === 12')
    state = page.evaluate('window.playbackController.state()')
    assert state['index'] == 1 and state['position'] == 4 and not state['paused']
    assert state['entry']['recordingId'] == 2 and state['entry']['sourceId'] == 22
    assert state['entry']['title'] == 'Song 1'
    retained = page.evaluate("JSON.parse(localStorage.getItem('tuneconsole.playback.queue'))")
    assert [entry['occurrenceId'] for entry in retained['entries']] == [11, 12, 13]
    assert youtube_player['commands'] == ['play']
    # A late end from song 1 shares this document's token, but cannot consume
    # the newly adopted song 2 or its retained successor.
    youtube_player['last_end'] = {'video_id': 'first-song', 'playback_id': playing['playback_id'],
                                  'sequence': 100, 'seen_at': youtube_player['sequence']}
    page.clock.run_for(200)
    assert page.evaluate('window.playbackController.state().entry.occurrenceId') == 12
    assert youtube_player['commands'] == ['play']


@pytest.mark.parametrize('tokened', [True, False])
def test_reloading_reconciles_the_saved_queue_with_actual_youtube_playback(youtube_player, page, tokened):
    token = 'current-playback' if tokened else None
    youtube_player['playing']['playback_id'] = token
    start(page)
    page.wait_for_function('window.playbackStarted')
    page.reload()
    page.add_script_tag(content=CONTROLLER.read_text())
    playing = {**youtube_player['playing'], 'position': 42, 'snapshot_age': 0}
    for invalid in ({'output_ready': False}, {'paused': None}, {'playback_id': 'old-playback'},
                    {'snapshot_age': 20}, {'video_id': 'other-song', 'playback_id': None}):
        page.evaluate('''async playing => await window.playbackController.observeYouTube(
          {connected: true, now_playing: playing}, performance.now())''', {**playing, **invalid})
        assert page.evaluate('window.playbackController.state().paused')
    page.evaluate('''async playing => await window.playbackController.observeYouTube(
      {connected: true, now_playing: playing}, performance.now())''', playing)
    state = page.evaluate('window.playbackController.state()')
    assert not state['paused'] and not state['pauseRequested']
    assert state['position'] == 42
    assert youtube_player['commands'] == ['play']
    youtube_player['last_end'] = {'video_id': 'first-song', 'playback_id': 'current-playback', 'sequence': 1}
    youtube_player['playing']['video_id'] = 'next-song'
    page.wait_for_function('window.playbackController.state()?.index === 1 && !window.playbackController.state().starting')
    assert youtube_player['commands'] == ['play', 'pause', 'play']


@pytest.mark.parametrize('restored', [False, True], ids=['current-document', 'after-navigation'])
@pytest.mark.parametrize('channel', ['status', 'poll', 'end-event'])
def test_token_matched_alternate_video_completes_and_starts_successor(youtube_player, page, channel, restored):
    start(page)
    page.wait_for_function('window.playbackStarted')
    if restored:
        page.reload()
        page.add_script_tag(content=CONTROLLER.read_text())
    sample = {'video_id': 'alternate-first-song', 'playback_id': 'current-playback',
              'ended': True, 'paused': True, 'output_ready': False, 'snapshot_age': 0}

    def successor(route):
        youtube_player['commands'].append('play')
        youtube_player['playing'] = {'video_id': 'next-song', 'playback_id': 'successor-playback',
                                     'paused': False, 'output_ready': True}
        route.fulfill(json={'ok': True, 'playback_id': 'successor-playback'})

    page.route('**/play', successor)
    if channel == 'status':
        page.evaluate('''sample => { void window.playbackController.observeYouTube(
            {connected: true, now_playing: sample}, performance.now()); }''', sample)
    else:
        # On a reloaded page, attach to a fresh matching output first so this
        # channel tests the source watcher rather than global status recovery.
        if restored:
            page.evaluate('''() => window.playbackController.observeYouTube({connected: true,
                now_playing: {video_id: 'first-song', playback_id: 'current-playback',
                              paused: false, output_ready: true, snapshot_age: 0}}, performance.now())''')
        if channel == 'end-event':
            youtube_player['last_end'] = {**sample, 'sequence': 1}
        else:
            youtube_player['playing'] = sample
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        return state?.index === 1 && !state.starting && !state.paused && !state.failed;
    }''', timeout=5000)
    assert youtube_player['playing']['video_id'] == 'next-song'
    assert youtube_player['playing']['output_ready']
    expected = ['play', 'play'] if restored and channel == 'status' else ['play', 'pause', 'play']
    assert youtube_player['commands'] == expected


def test_token_matched_alternate_output_confirms_start_and_native_controls(youtube_player, page):
    youtube_player['playing']['video_id'] = 'alternate-first-song'
    start(page)
    page.wait_for_function('window.playbackStarted', timeout=5000)
    state = page.evaluate('window.playbackController.state()')
    assert not state['paused'] and not state['starting'] and not state.get('failed')
    assert state['entry']['videoId'] == 'alternate-first-song'
    page.evaluate("() => window.playbackController.command('pause')")
    page.evaluate('() => window.playbackController.seek(42)')
    assert youtube_player['controls'] == [
        {'action': ['pause'], 'videoId': ['alternate-first-song'], 'confirm': ['true']},
        {'videoId': ['alternate-first-song'], 'position': ['42']},
    ]
