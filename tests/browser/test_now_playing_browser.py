"""Space controls playback while respecting search and focused buttons."""
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect
from websockets.sync.client import connect

from tests.home_fixture_support import returning_listener
from tests.onboarding_support import publish_personal_mix
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


def test_source_link_survives_a_source_free_player_transition(live_app, page):
    status = {'connected': True, 'now_playing': {
        'video_id': 'playing', 'title': 'Sourced song', 'artist': 'Artist', 'paused': False,
        'source': {'kind': 'album', 'title': 'An album', 'url': '/album?browse=MPRE'}}}
    page.route('**/bridge/status', lambda route: route.fulfill(json=status))
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(live_app + '/artists')
    source = page.locator('.global-now-playing .hs-source')
    expect(source).to_have_attribute('href', '/album?browse=MPRE')
    page.evaluate("""() => window.dispatchEvent(new CustomEvent('playback-state', {detail: {
      entry: {videoId: 'local-song', title: 'Source-free song', artist: 'Artist'}, paused: false
    }}))""")
    expect(page.locator('.global-now-playing .hs-now-title')).to_have_text('Source-free song')
    expect(source).to_have_count(0)
    page.evaluate("""() => window.dispatchEvent(new CustomEvent('playback-state', {
      detail: {entry: null}
    }))""")
    expect(source).to_have_attribute('href', '/album?browse=MPRE')
    assert not errors


def test_now_playing_retains_the_song_during_a_status_read_failure(live_app, page):
    song = {'video_id': 'playing', 'title': 'Still playing', 'artist': 'Artist',
            'paused': False, 'position': 40, 'duration': 180}
    status = {'connected': True, 'now_playing': song}
    page.route('**/bridge/status', lambda route: route.fulfill(
        json=status) if status is not None else route.fulfill(status=503))
    commands = []
    page.on('request', lambda request: commands.append(request.url)
            if request.method == 'POST' and '/now-playing/' in request.url else None)

    page.goto(live_app + '/artists')
    card = page.locator('.global-now-playing')
    expect(card.locator('.hs-now-title')).to_have_text('Still playing')
    expect(card.get_by_role('progressbar', name='Track progress')).to_be_visible()
    expect(card.get_by_role('button', name='Pause', exact=True)).to_be_enabled()

    status = None
    page.evaluate('window.playbackStatus.refresh()')
    expect(card.locator('.hs-now-title')).to_have_text('Still playing')
    expect(card.get_by_role('progressbar', name='Track progress')).to_be_hidden()
    expect(card.get_by_role('button', name='Play or pause')).to_be_disabled()
    expect(card.get_by_role('button', name='Next / skip')).to_be_disabled()
    assert page.evaluate("window.playbackController.command('toggle')") is False
    assert not commands

    status = {'connected': True, 'now_playing': {**song, 'video_id': 'next', 'title': 'Next song'}}
    page.evaluate('window.playbackStatus.refresh()')
    expect(card.locator('.hs-now-title')).to_have_text('Next song')
    expect(card.get_by_role('button', name='Pause', exact=True)).to_be_enabled()
    status = {'connected': False}
    page.evaluate('window.playbackStatus.refresh()')
    expect(card).to_be_hidden()


@pytest.mark.parametrize('selected,other', [
    (('On air', 'radio', 'ArrowLeft'), ('Mix tapes', 'directions', 'ArrowRight')),
    (('Mix tapes', 'directions', 'ArrowRight'), ('On air', 'radio', 'ArrowLeft')),
], ids=['on-air', 'mix-tapes'])
def test_space_pauses_and_resumes_radio_while_home_tab_keeps_focus(live_app, page, store, selected, other):
    store.settings.set_setting('last_sync_at', '1')
    store.settings.set_setting('onboard_dismissed', '1')
    tracks = publish_personal_mix(store, now=1)
    returning_listener(store, 'radio', 'mixes')
    store.settings.set_setting('radio_seed_offer', json.dumps({'tracks': tracks, 'menu_id': 'keyboard'}))

    requests = []
    page.on('request', lambda request: requests.append(urlsplit(request.url).path)
            if request.method == 'POST' and urlsplit(request.url).path in ('/home/format', '/now-playing/toggle')
            else None)

    with connect(live_app.replace('http://', 'ws://') + '/bridge/ws',
                 origin=EXTENSION_ORIGIN, open_timeout=5) as extension:
        def heartbeat(paused):
            extension.send(json.dumps({'type': 'now-heartbeat', 'videoId': 'radio-song',
                'title': 'Playing on Radio', 'artist': 'Artist', 'playlist': 'PLRADIO', 'paused': paused}))

        heartbeat(False)
        tab_name, tab_area, next_key = selected
        other_name, other_area, previous_key = other
        page.goto(f'{live_app}/#{other_area}')
        player = page.locator('.global-now-playing')
        expect(player.get_by_role('button', name='Pause', exact=True)).to_be_visible()
        tab = page.get_by_role('tab', name=tab_name, exact=True)
        other_tab = page.get_by_role('tab', name=other_name, exact=True)
        expect(other_tab).to_have_attribute('aria-selected', 'true')
        with page.expect_response('**/home/format'):
            tab.click()
        expect(tab).to_be_focused()
        expect(tab).to_have_attribute('aria-selected', 'true')

        for paused in (True, False):
            with page.expect_response('**/now-playing/toggle?*') as response:
                if paused:
                    page.keyboard.down('Space')
                    page.keyboard.down('Space')  # A held key repeats before release.
                    page.keyboard.up('Space')
                else:
                    page.keyboard.press('Space')
            assert response.value.json() == {'ok': True}
            frame = json.loads(extension.recv(timeout=5))
            while frame == {'ping': 1}:
                frame = json.loads(extension.recv(timeout=5))
            assert frame == {'type': 'playpause', 'action': 'pause' if paused else 'play',
                             'videoId': 'radio-song', 'playlist': 'PLRADIO'}
            heartbeat(paused)
            page.evaluate('window.playbackStatus.refresh()')
            expect(player.get_by_role('button', name='Play' if paused else 'Pause', exact=True)).to_be_visible()
            expect(tab).to_be_focused()
            expect(tab).to_have_attribute('aria-selected', 'true')
            expect(page).to_have_url(f'{live_app}/#{tab_area}')

        assert requests == ['/home/format', '/now-playing/toggle', '/now-playing/toggle']
        tab.press(next_key)
        expect(other_tab).to_be_focused()
        expect(tab).to_have_attribute('aria-selected', 'true')
        with page.expect_response('**/home/format'):
            page.keyboard.press('Space')
        expect(other_tab).to_have_attribute('aria-selected', 'true')
        other_tab.press(previous_key)
        expect(tab).to_be_focused()
        with page.expect_response('**/home/format'):
            page.keyboard.press('Space')
        expect(tab).to_have_attribute('aria-selected', 'true')
        assert requests[3:] == ['/home/format', '/home/format']


def test_space_after_pointer_skip_pauses_new_song_instead_of_skipping_again(live_app, page, pytestconfig):
    # Use the real queue/controller with a connected, controlled YouTube output.
    entries = [{'source': 'youtube', 'videoId': video, 'title': title, 'artist': 'Artist',
                'playlistId': 1, 'occurrenceId': 11 + index, 'radio': {'episode_id': 'episode'}}
               for index, (video, title) in enumerate([
                   ('white-lies', 'White Lies'), ('radiohead', 'Radiohead'),
                   ('third-song', 'Third song'), ('fourth-song', 'Fourth song')])]
    remote = {'playing': None, 'index': 0}
    launches, skips, controls = [], [], []

    def playing_for(index):
        song = entries[index]
        return {'video_id': song['videoId'], 'playback_id': song['videoId'] + '-playback', 'paused': False,
                'output_ready': True, 'snapshot_age': 0, 'title': song['title'], 'artist': song['artist'],
                'queue_entry': song}

    def resolve(route):
        occurrence = int(urlsplit(route.request.url).path.rsplit('/', 1)[1])
        route.fulfill(json={'entry': entries[occurrence - 11]})

    def launch(route):
        video = parse_qs(urlsplit(route.request.post_data_json['url']).query)['v'][0]
        launches.append(video)
        remote['index'] = next(i for i, entry in enumerate(entries) if entry['videoId'] == video)
        remote['playing'] = playing_for(remote['index'])
        route.fulfill(json={'ok': True, 'playback_id': video + '-playback'})

    def next_track(route):
        data = route.request.post_data_json
        skips.append(data)
        remote['index'] = min(remote['index'] + 1, len(entries) - 1)
        remote['playing'] = playing_for(remote['index'])
        route.fulfill(json={'ok': True})

    def toggle(route):
        data = parse_qs(urlsplit(route.request.url).query)
        action = data['action'][0]
        if 'videoId' in data:
            assert data['videoId'] == [remote['playing']['video_id']]
        if action == 'toggle':
            action = 'play' if remote['playing']['paused'] else 'pause'
        controls.append(action)
        remote['playing']['paused'] = action == 'pause'
        route.fulfill(json={'ok': True})

    def release_source(route):
        remote['playing']['paused'] = True
        route.fulfill(json={'ok': True})

    page.route('**/bridge/status', lambda route: route.fulfill(
        json={'connected': True, 'now_playing': remote['playing']}))
    page.route('**/bridge/track-end', lambda route: route.fulfill(
        json={'connected': True, 'playing': remote['playing'], 'seen_at': len(launches) + len(skips), 'last_end': None}))
    page.route('**/playback/playlist/**', resolve)
    page.route('**/play', launch)
    page.route('**/now-playing/next', next_track)
    page.route('**/now-playing/toggle?*', toggle)
    page.route('**/home/tv/takeover', release_source)
    page.goto(live_app + '/artists')
    card = page.locator('.global-now-playing')
    page.evaluate('entries => window.playbackController.play(entries)', entries[:2])
    page.evaluate('window.playbackStatus.refresh()')
    expect(card.locator('.hs-now-title')).to_have_text('White Lies')
    next_button = card.get_by_role('button', name='Next / skip')
    with page.expect_response('**/now-playing/next'):
        next_button.click()
    page.evaluate('window.playbackStatus.refresh()')
    expect(card.locator('.hs-now-title')).to_have_text('Radiohead')
    expect(next_button).not_to_be_focused()
    controls.clear()
    for paused in (True, False):
        with page.expect_response('**/now-playing/toggle?*'):
            if paused:
                page.keyboard.down('Space')
                page.keyboard.down('Space')
                page.keyboard.up('Space')
            else:
                page.keyboard.press('Space')
        page.evaluate('window.playbackStatus.refresh()')
        expect(card.get_by_role('button', name='Play' if paused else 'Pause', exact=True)).to_be_visible()
        assert remote['playing']['paused'] is paused
        assert launches == ['white-lies']
        assert skips == [{'videoId': 'white-lies'}]
    assert controls == ['pause', 'play']
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'next-space-resumed.png')
    # Deliberate keyboard focus still activates Next with both Space and Enter.
    next_button.focus()
    for key, occurrence in (('Space', 13), ('Enter', 14)):
        with page.expect_response('**/now-playing/next'):
            page.keyboard.press(key)
        page.evaluate('window.playbackStatus.refresh()')
        expect(card.locator('.hs-now-title')).to_have_text(entries[occurrence - 11]['title'])
        expect(next_button).to_be_focused()
    assert launches == ['white-lies']
    assert skips == [{'videoId': entry['videoId']} for entry in entries[:-1]]


def test_space_controls_playback_without_intercepting_search_or_focused_buttons(live_app, page, store):
    status = {'connected': True, 'now_playing': {
        'video_id': 'keyboard', 'title': 'Song', 'artist': 'Artist', 'paused': False}}
    page.route('**/bridge/status', lambda route: route.fulfill(json=status))
    commands = []

    def toggle(route):
        commands.append(route.request.url)
        status['now_playing']['paused'] = not status['now_playing']['paused']
        route.fulfill(json={'ok': True})

    page.route('**/now-playing/toggle*', toggle)
    page.goto(live_app + '/artists')
    player = page.locator('.global-now-playing')
    expect(player).to_be_visible()
    page.locator('body').click(position={'x': 600, 'y': 600})
    page.keyboard.press('Space')
    expect(player.get_by_role('button', name='Play', exact=True)).to_be_visible()
    assert len(commands) == 1
    page.get_by_role('button', name='Search music…', exact=True).click()
    search = page.get_by_role('searchbox', name='Search music', exact=True)
    search.fill('two')
    search.press('Space')
    expect(search).to_have_value('two ')
    assert len(commands) == 1
    page.get_by_role('button', name='Close music search', exact=True).click()
    player.get_by_role('button', name='Play', exact=True).focus()
    page.keyboard.press('Space')
    expect(player.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    assert len(commands) == 2
    account = store.accounts.get_accounts()[0].id
    pid = store.playlists.upsert_playlist(account, 'PLKEYBOARD', 'Keyboard mix', 2, 'h', 1)
    tracks = [store.tracks.upsert_track(video, video, 'Artist', '', 180, 1)
              for video in ('keyboard', 'other')]
    store.playlists.set_playlist_tracks(pid, tracks)
    ratings = []
    current_recording = store.tracks.recording_for_source('keyboard')

    def rate(route):
        if route.request.method == 'GET':
            rec_id = int(route.request.url.split('/')[-2])
            cur = status['now_playing'].get('likeStatus', 'INDIFFERENT') if rec_id == current_recording else 'INDIFFERENT'
            route.fulfill(json={'recording_id': rec_id, 'status': cur})
            return
        ratings.append(route.request.post_data)
        if '/recording/' in route.request.url:
            rec_id = int(route.request.url.split('/')[-2])
            new_status = parse_qs(route.request.post_data)['status'][0]
            if rec_id == current_recording:
                status['now_playing']['likeStatus'] = new_status
            route.fulfill(json={'ok': True, 'recording_id': rec_id, 'status': new_status})
            return
        if route.request.url.endswith('/now-playing/rate'):
            new_status = route.request.post_data_json['likeStatus']
            status['now_playing']['likeStatus'] = new_status
            route.fulfill(json={'ok': True, 'status': new_status})
        else:
            route.fulfill(body='')

    page.route('**/now-playing/rate', rate)
    page.route('**/track/recording/*/rating', rate)
    page.goto(f'{live_app}/playlist/{pid}')
    for video in ('keyboard', 'other'):
        heart = page.locator(f'tr[data-vid="{video}"] .like-btn')
        for pressed in ('true', 'false'):
            with page.expect_request(lambda request: request.url.endswith(('/now-playing/rate', '/rating'))):
                heart.click()
            expect(heart).to_have_attribute('aria-pressed', pressed)
            before = len(ratings)
            toggles = len(commands)
            with page.expect_request('**/now-playing/toggle*'):
                page.keyboard.press('Space')
            expect(player.get_by_role('button', name='Play' if status['now_playing']['paused'] else 'Pause', exact=True)).to_be_visible()
            assert len(commands) == toggles + 1
            assert len(ratings) == before
            expect(heart).to_have_attribute('aria-pressed', pressed)
        # Deliberate keyboard focus retains native Space/Enter rating activation.
        heart.focus()
        toggles = len(commands)
        for key, pressed in (('Space', 'true'), ('Enter', 'false')):
            with page.expect_request(lambda request: request.url.endswith(('/now-playing/rate', '/rating'))):
                page.keyboard.press(key)
            expect(heart).to_have_attribute('aria-pressed', pressed)
            expect(heart).to_be_focused()
            assert len(commands) == toggles

    # Pointer clicks on Now Playing dock controls also release focus so Space still toggles playback.
    dock_heart = player.locator('.hs-heart')
    with page.expect_request(lambda request: request.url.endswith(('/now-playing/rate', '/rating'))):
        dock_heart.click()
    expect(dock_heart).not_to_be_focused()
    before_ratings = len(ratings)
    toggles = len(commands)
    with page.expect_request('**/now-playing/toggle*'):
        page.keyboard.press('Space')
    assert len(commands) == toggles + 1
    assert len(ratings) == before_ratings
    dock_playpause = player.locator('.hs-playpause')
    with page.expect_request('**/now-playing/toggle*'):
        dock_playpause.click()
    expect(dock_playpause).not_to_be_focused()
