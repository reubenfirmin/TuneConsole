"""Document navigation must preserve queue intent without inventing output."""

from pathlib import Path

import pytest
from playwright.sync_api import expect


pytestmark = pytest.mark.browser
CONTROLLER = Path('src/yt_playlist/web/static/playback-controller.js')
PLAYER_CARD = Path('src/yt_playlist/web/static/player-card.js')
ORIGIN = 'http://localhost:18773'


@pytest.mark.parametrize('paused', [False, True])
def test_rendered_player_can_clear_and_restore_its_track(live_app, page, paused):
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    presence = {'connected': True, 'now_playing': {
        'video_id': 'current-song', 'title': 'Current song', 'artist': 'Artist', 'paused': paused}}
    page.route('**/bridge/status', lambda route: route.fulfill(json=presence))
    page.goto(live_app + '/artists')
    card = page.locator('.global-now-playing')
    expect(card.locator('.hs-now-title')).to_have_text('Current song')
    expect(card.get_by_role('button', name='Play' if paused else 'Pause', exact=True)).to_be_visible()
    assert ('favicon.svg' if paused else 'favicon-playing.svg') in page.locator('link[rel="icon"]').get_attribute('href')
    presence['now_playing'] = None
    page.evaluate("data => window.dispatchEvent(new CustomEvent('bridge-status', {detail: data}))", presence)
    expect(card).to_be_hidden()
    expect(card.locator('.hs-now')).to_have_count(0)
    presence['now_playing'] = {'video_id': 'next-song', 'title': 'Next song', 'artist': 'Next artist', 'paused': False}
    page.evaluate("data => window.dispatchEvent(new CustomEvent('bridge-status', {detail: data}))", presence)
    expect(card.locator('.hs-now-title')).to_have_text('Next song')
    expect(card.locator('.hs-now-artist')).to_have_text('Next artist')
    expect(card.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    assert 'favicon-playing.svg' in page.locator('link[rel="icon"]').get_attribute('href')
    assert 'paused' not in card.locator('.hs-now').get_attribute('class').split()
    assert not errors


def test_owned_queue_updates_playing_favicon_only_after_output_is_confirmed(live_app, page):
    page.route('**/bridge/status', lambda route: route.fulfill(json={'connected': False}))
    page.goto(live_app + '/artists')
    icon = page.locator('link[rel="icon"][data-playing-href]')
    expect(icon).to_have_count(1)
    entry = {'source': 'local', 'mediaUrl': '/local-audio/7', 'title': 'Local song', 'artist': 'Artist'}

    def state(**changes):
        detail = {'entry': entry, 'paused': False, 'starting': False,
                  'restored': False, 'pauseRequested': False, **changes}
        page.evaluate("detail => window.dispatchEvent(new CustomEvent('playback-state', {detail}))", detail)
        return icon.get_attribute('href')

    assert 'favicon.svg' in state(starting=True)
    assert 'favicon-playing.svg' in state()
    assert 'favicon.svg' in state(paused=True)
    assert 'favicon-playing.svg' in state()
    assert 'favicon.svg' in state(pauseRequested=True)
    assert 'favicon.svg' in state(restored=True)
    assert 'favicon.svg' in state(failed=True)
    assert 'favicon-playing.svg' in state()
    assert 'favicon.svg' in state(entry=None)
    assert '#ffe66d' in page.request.get(live_app + '/static/favicon-playing.svg').text()


@pytest.fixture
def navigating_queue(page):
    remote = {'playing': None, 'sequence': 0, 'confirm': True, 'events': []}
    starts, continuations, pauses = [], [], []
    entries = [{'source': 'youtube', 'videoId': f'song-{index}', 'playlistId': 1,
                'occurrenceId': index + 1, 'recordingId': index + 1,
                'radio': {'episode_id': 'current-radio'}} for index in range(4)]

    def respond(route):
        path = route.request.url.partition(ORIGIN)[2]
        if path in ('/', '/tools'):
            route.fulfill(content_type='text/html', body='<title>Playback navigation</title>')
        elif path == '/play':
            video = route.request.post_data_json['url'].partition('?v=')[2]
            starts.append(video)
            remote['events'].append('play:' + video)
            remote['playing'] = {'video_id': video, 'playback_id': f'play-{len(starts)}',
                                 'paused': not remote['confirm'], 'output_ready': remote['confirm']}
            route.fulfill(json={'ok': True, 'playback_id': remote['playing']['playback_id']})
        elif path == '/home/tv/takeover':
            remote['events'].append('stop:' + remote['playing']['video_id'])
            remote['playing'].update(paused=True, output_ready=False)
            route.fulfill(json={'ok': True})
        elif path == '/bridge/track-end':
            remote['sequence'] += 1
            route.fulfill(json={'connected': True, 'seen_at': remote['sequence'],
                                'playing': remote['playing'], 'last_end': None})
        elif path == '/radio/continue':
            occurrence = route.request.post_data_json['occurrence_id']
            continuations.append(occurrence)
            route.fulfill(json={'ok': True, 'entries': [entries[occurrence]]})
        elif path.startswith('/playback/playlist/'):
            occurrence = int(path.split('/')[4].split('?')[0])
            route.fulfill(json={'entry': entries[occurrence - 1]})
        elif path.startswith('/now-playing/toggle'):
            paused = 'action=pause' in path
            pauses.append(paused)
            remote['playing'].update(paused=paused)
            route.fulfill(json={'ok': True})
        else:
            route.fulfill(json={'ok': True})

    page.context.route(ORIGIN + '/**', respond)
    page.goto(ORIGIN)
    page.add_script_tag(content=CONTROLLER.read_text())
    page.evaluate('entries => window.playbackController.play(entries)', entries[:1])
    page.evaluate("window.playbackController.command('next')")
    assert starts == ['song-0', 'song-1']
    return remote, starts, continuations, pauses


def navigate(page):
    page.goto(ORIGIN + '/tools')
    page.add_script_tag(content=CONTROLLER.read_text())
    restored = page.evaluate('window.playbackController.state()')
    assert restored['index'] == 1 and restored['entry']['videoId'] == 'song-1'
    assert restored['restored']
    assert restored['paused'], 'Navigation has not yet confirmed the native output'


def test_explicit_play_moves_ownership_from_another_tab(navigating_queue, page):
    remote, starts, _, _ = navigating_queue
    second = page.context.new_page()
    try:
        second.goto(ORIGIN + '/tools')
        second.add_script_tag(content=CONTROLLER.read_text())
        assert second.evaluate('window.playbackController.state().restored')
        selected = {'source': 'youtube', 'videoId': 'song-2', 'playlistId': 1,
                    'occurrenceId': 3, 'recordingId': 3, 'radio': {'episode_id': 'current-radio'}}
        second.evaluate('entry => window.playbackController.play([entry])', selected)
        second.wait_for_function('''() => {
          const state = window.playbackController.state();
          return state?.entry.videoId === 'song-2' && !state.paused && !state.starting;
        }''')
        assert starts == ['song-0', 'song-1', 'song-2']
        assert remote['events'][-2:] == ['stop:song-1', 'play:song-2']
        assert remote['playing']['video_id'] == 'song-2' and not remote['playing']['paused']
    finally:
        second.close()


def observe(page, playing):
    page.evaluate('''playing => window.playbackController.observeYouTube({connected: true,
        now_playing: {snapshot_age: 0, ...playing}}, performance.now())''', playing)


@pytest.mark.parametrize('pause', ['none', 'native', 'listener', 'listener-after-navigation'])
def test_second_song_finishes_before_navigation_reattaches_output(navigating_queue, page, pause):
    remote, starts, continuations, pauses = navigating_queue
    if pause == 'native':
        remote['playing'].update(paused=True)
        observe(page, remote['playing'])
    elif pause == 'listener':
        page.evaluate("window.playbackController.command('pause')")
    navigate(page)
    if pause == 'listener-after-navigation':
        page.evaluate("window.playbackController.command('pause')")
        assert pauses == [True], 'Pause must reach the native output before reattachment'
    remote['playing'].update(ended=True, paused=True, output_ready=False)
    observe(page, remote['playing'])
    state = page.evaluate('window.playbackController.state()')
    assert state['index'] == 2 and continuations == [1, 2]
    if pause.startswith('listener'):
        assert state['paused'] and state['pauseRequested'] and starts == ['song-0', 'song-1']
        # The retained successor is still playable through the ordinary control.
        page.evaluate("window.playbackController.command('play')")
        state = page.evaluate('window.playbackController.state()')
    assert not state['paused'] and not state['starting'] and not state.get('failed')
    assert starts == ['song-0', 'song-1', 'song-2']
    assert remote['playing']['video_id'] == 'song-2' and remote['playing']['paused'] is False


@pytest.mark.parametrize('invalid', [
    {'video_id': 'unrelated-song', 'playback_id': None},
    {'video_id': 'unrelated-song', 'playback_id': 'older-playback'},
    {'playback_id': 'older-playback'}, {'snapshot_age': 20},
    {'ended': False},
])
def test_navigation_requires_matching_fresh_completion(navigating_queue, page, invalid):
    remote, starts, continuations, _ = navigating_queue
    navigate(page)
    ended = {**remote['playing'], 'ended': True, 'paused': True, 'output_ready': False}
    observe(page, {**ended, **invalid})
    assert starts == ['song-0', 'song-1'] and continuations == [1]
    assert page.evaluate('window.playbackController.state().index') == 1
    observe(page, ended)
    assert starts == ['song-0', 'song-1', 'song-2'] and continuations == [1, 2]


@pytest.mark.parametrize('invalid', [None, 'old-token', 'old-snapshot'])
def test_ended_resumable_player_reconciles_without_active_presence(navigating_queue, page, invalid):
    remote, starts, continuations, _ = navigating_queue
    navigate(page)
    terminal = {**remote['playing'], 'ended': True, 'paused': True,
                'output_ready': False, 'snapshot_age': 12}
    if invalid == 'old-token':
        terminal['playback_id'] = 'another-playback'
    elif invalid == 'old-snapshot':
        terminal['snapshot_age'] = 301
    page.evaluate('''terminal => window.playbackController.observeYouTube({connected: true,
        now_playing: null, resumable_player: terminal}, performance.now())''', terminal)
    if invalid:
        assert page.evaluate('window.playbackController.state().index') == 1
        assert starts == ['song-0', 'song-1'] and continuations == [1]
    else:
        page.wait_for_function('window.playbackController.state()?.index === 2')
        assert starts == ['song-0', 'song-1', 'song-2'] and continuations == [1, 2]
        assert remote['playing']['video_id'] == 'song-2' and not remote['playing']['paused']


def test_finished_resumable_player_does_not_populate_now_playing_card(page):
    page.route(ORIGIN + '/**', lambda route: route.fulfill(content_type='text/html',
                                                          body='<title>Playback card</title>'))
    page.goto(ORIGIN)
    page.add_script_tag(content=PLAYER_CARD.read_text())
    displayed = page.evaluate('''() => {
      window.playbackStatus = {progress: () => null};
      const card = playerStatus();
      card.apply({connected: true, now_playing: null, radio_resume: null,
        resumable_player: {video_id: 'finished-song', title: 'Finished song',
          paused: true, ended: true, snapshot_age: 10}});
      return card.nowPlaying;
    }''')
    assert displayed is None


def test_navigation_waits_for_successor_output_before_reporting_playback(navigating_queue, page):
    remote, starts, _, _ = navigating_queue
    navigate(page)
    remote['confirm'] = False
    remote['playing'].update(ended=True, paused=True, output_ready=False)
    with page.expect_response(ORIGIN + '/play'):
        page.evaluate('''playing => { void window.playbackController.observeYouTube({connected: true,
            now_playing: {...playing, snapshot_age: 0}}, performance.now()); }''', remote['playing'])
    page.wait_for_function('window.playbackController.state()?.index === 2')
    page.wait_for_function('window.playbackController.state()?.starting')
    assert page.evaluate('window.playbackController.state().paused')
    assert starts == ['song-0', 'song-1', 'song-2']
    remote['playing'].update(paused=False, output_ready=True)
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        return state?.index === 2 && !state.paused && !state.starting;
    }''')


def test_navigation_accepts_a_fresh_heartbeat_from_before_document_creation(navigating_queue, page):
    remote, starts, _, _ = navigating_queue
    navigate(page)
    # performance.now() restarts with the document. A matching heartbeat from
    # before navigation can still be fresh; it has no local acquisition boundary.
    page.evaluate('''playing => window.playbackController.observeYouTube({connected: true,
        now_playing: {...playing, snapshot_age: 2}}, 100)''', remote['playing'])
    assert not page.evaluate('window.playbackController.state().paused')
    assert starts == ['song-0', 'song-1'], 'Reconciliation must not restart an already playing song'


@pytest.mark.parametrize('paused', [False, True])
def test_restored_card_controls_preserve_intent_without_claiming_output(navigating_queue, page, paused):
    remote, starts, _, pauses = navigating_queue
    if paused:
        page.evaluate("window.playbackController.command('pause')")
    navigate(page)
    page.add_script_tag(content=PLAYER_CARD.read_text())
    page.evaluate('''() => {
        window.playbackStatus = {progress: () => null};
        window.card = playerStatus();
        window.card.applyProgress = () => {};
        window.card.applyQueue(window.playbackController.state());
    }''')
    assert page.evaluate('window.card.nowPlaying.paused'), 'Unconfirmed output must not animate as playing'
    assert page.evaluate('window.card.controlPaused()') is paused
    page.evaluate("window.playbackController.command('toggle')")
    state = page.evaluate('window.playbackController.state()')
    assert state['paused'] is not paused and state['pauseRequested'] is not paused
    assert not state['restored']
    assert pauses == [True]
    assert starts == (['song-0', 'song-1', 'song-1'] if paused else ['song-0', 'song-1'])
