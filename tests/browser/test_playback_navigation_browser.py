"""Document navigation must preserve queue intent without inventing output."""

from pathlib import Path

import pytest
from playwright.sync_api import expect
from tests.browser.playback_socket import mock_playback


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
    push = mock_playback(page, presence)
    page.goto(live_app + '/artists')
    card = page.locator('.global-now-playing')
    expect(card.locator('.hs-now-title')).to_have_text('Current song')
    expect(card.get_by_role('button', name='Play' if paused else 'Pause', exact=True)).to_be_visible()
    assert ('favicon.svg' if paused else 'favicon-playing.svg') in page.locator('link[rel="icon"]').get_attribute('href')
    presence['now_playing'] = None
    push()
    expect(card).to_be_hidden()
    expect(card.locator('.hs-now')).to_have_count(0)
    presence['now_playing'] = {'video_id': 'next-song', 'title': 'Next song', 'artist': 'Next artist', 'paused': False}
    push()
    expect(card.locator('.hs-now-title')).to_have_text('Next song')
    expect(card.locator('.hs-now-artist')).to_have_text('Next artist')
    expect(card.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    assert 'favicon-playing.svg' in page.locator('link[rel="icon"]').get_attribute('href')
    assert 'paused' not in card.locator('.hs-now').get_attribute('class').split()
    assert not errors


def test_owned_queue_updates_playing_favicon_only_after_output_is_confirmed(live_app, page):
    mock_playback(page, {'connected': False})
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
    remote = {'playing': None, 'confirm': True, 'events': []}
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
    page.evaluate('''playing => window.playbackController.observeYouTube({connected: true,
        now_playing: {snapshot_age: 0, ...playing}}, performance.now())''', remote['playing'])
    assert starts == ['song-0']
    return remote, starts, continuations, pauses


def navigate(page):
    page.goto(ORIGIN + '/tools')
    page.add_script_tag(content=CONTROLLER.read_text())
    restored = page.evaluate('window.playbackController.state()')
    assert restored['index'] == 0 and restored['entry']['videoId'] == 'song-0'
    assert restored['restored']
    assert restored['paused'], 'Navigation has not yet confirmed the native output'


def test_restored_tab_cannot_start_a_second_local_successor(navigating_queue, page):
    remote, _, continuations, _ = navigating_queue
    other = page.context.new_page()
    try:
        other.goto(ORIGIN + '/tools')
        other.evaluate('''() => {
            const key = 'tuneconsole.playback.queue';
            const saved = JSON.parse(localStorage.getItem(key));
            saved.entries[0].localAfter = true;
            localStorage.setItem(key, JSON.stringify(saved));
        }''')
        other.add_script_tag(content=CONTROLLER.read_text())
        assert other.evaluate('window.playbackController.state().restored')
        other.evaluate('''async playing => {
            const end = {video_id: playing.video_id, playback_id: playing.playback_id};
            await window.playbackController.observeYouTube({connected: true, last_end: end}, performance.now());
            await navigator.locks.request('tuneconsole-playback', {ifAvailable: true}, lock => {
                if (lock) throw Error('The original tab lost playback ownership');
            });
        }''', remote['playing'])
        assert not continuations
        assert other.evaluate('window.playbackController.state().restored')
    finally:
        other.close()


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
        second.evaluate('''playing => window.playbackController.observeYouTube({connected: true,
            now_playing: {snapshot_age: 0, ...playing}}, performance.now())''', remote['playing'])
        second.wait_for_function('''() => {
          const state = window.playbackController.state();
          return state?.entry.videoId === 'song-2' && !state.paused && !state.starting;
        }''')
        assert starts == ['song-0', 'song-2']
        assert remote['events'][-2:] == ['play:song-0', 'play:song-2']
        assert remote['playing']['video_id'] == 'song-2' and not remote['playing']['paused']
    finally:
        second.close()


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


def test_navigation_accepts_a_fresh_heartbeat_from_before_document_creation(navigating_queue, page):
    remote, starts, _, _ = navigating_queue
    navigate(page)
    # performance.now() restarts with the document. A matching heartbeat from
    # before navigation can still be fresh; it has no local acquisition boundary.
    page.evaluate('''playing => window.playbackController.observeYouTube({connected: true,
        now_playing: {...playing, snapshot_age: 2}}, 100)''', remote['playing'])
    assert not page.evaluate('window.playbackController.state().paused')
    assert starts == ['song-0'], 'Reconciliation must not restart an already playing song'


@pytest.mark.parametrize('paused', [False, True])
def test_restored_card_controls_preserve_intent_without_claiming_output(navigating_queue, page, paused):
    remote, starts, _, pauses = navigating_queue
    if paused:
        page.evaluate("window.playbackController.command('pause')")
    navigate(page)
    page.add_script_tag(content=PLAYER_CARD.read_text())
    page.evaluate('''() => {
        window.tcRatings = {observe() {}, current: () => null};
        window.playbackStatus = {progress: () => null, snapshot: {connected: true,
            now_playing: {video_id: 'song-0', title: 'Song 0', artist: 'Artist', paused: true}}};
        window.card = playerStatus();
        window.card.applyProgress = () => {};
        window.card.applyQueue(window.playbackController.state());
        window.playbackStatus.snapshot = null;
    }''')
    assert page.evaluate('window.card.nowPlaying.paused'), 'Unconfirmed output must not animate as playing'
    page.evaluate("window.playbackController.command('toggle')")
    if paused:
        page.evaluate('''playing => window.playbackController.observeYouTube({connected: true,
            now_playing: {snapshot_age: 0, ...playing}}, performance.now())''', remote['playing'])
        page.wait_for_function('!window.playbackController.state().paused')
    state = page.evaluate('window.playbackController.state()')
    assert state['paused'] is not paused and state['pauseRequested'] is not paused
    assert not state['restored']
    assert pauses == [True]
    assert starts == (['song-0', 'song-0'] if paused else ['song-0'])
