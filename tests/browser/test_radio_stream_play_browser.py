"""Stream artwork plays a specific song; artist and song links navigate independently."""
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, expect

from tests.browser.radio_ui_support import radio_ui
from tests.template_support import web_templates


def show_session(page, api):
    for index, track in enumerate(api.tracks):
        track.update(album=f'Album {index + 1}', album_browse_id=f'MPRE{index}')
    api.ready['menu_id'] = 'visible-streams'
    api.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
        session=api.ready, tracks=api.tracks)
    api.state = api.ready
    expect(page.locator('.radio-session')).to_be_visible(timeout=6000)


def test_acknowledged_song_leaves_rendered_up_next_before_new_planning(page, radio_ui, request):
    from yt_playlist.web.radio_projection import saved_view

    api = radio_ui
    show_session(page, api)
    expect(page.locator('.radio-proposed-track[data-video-id="radio1"]')).to_have_count(1)
    # Keep exactly the old plan. Only acknowledgement and its projection change.
    api.state = saved_view({**api.ready, 'position': 1, 'furthest': 1, 'heard': api.tracks[:2],
        'directions': {'slots': api.ready['directions'], 'active': 0, 'menu_id': 'visible-streams'}}, active=True)
    api.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
        session=api.state, tracks=api.state['history'])
    page.wait_for_function('Alpine.$data(document.querySelector(".radio-home")).state.position === 1')
    api.observe(api.tracks[1])
    expect(page.locator('.radio-proposed-track[data-video-id="radio1"]')).to_have_count(0)
    expect(page.locator('.radio-direction[data-slot="0"] .radio-proposed-track').first).to_have_attribute(
        'data-video-id', 'radio2')
    expect(page.locator('.radio-playing')).to_have_attribute('data-vid', 'radio1')
    page.locator('.radio-session').screenshot(path=Path(request.config.getoption('output')) / 'radio-acknowledged-preview.png')


def test_reassociated_recording_renders_once_with_current_heart_and_replay_position(page, radio_ui, request):
    from yt_playlist.web.radio_projection import saved_view

    api = radio_ui
    old = {**api.tracks[0], 'liked': False}
    current = api.tracks[0]
    current.update(key='@musicbrainz-recording:identified', recording_id=18677, liked=True)
    show_session(page, api)
    api.state = saved_view({**api.ready, 'position': 1, 'furthest': 1, 'heard': [old],
        'directions': {'slots': api.ready['directions'], 'active': 0, 'menu_id': 'visible-streams'}}, active=True)
    api.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
        session=api.state, tracks=api.state['history'])
    rows = page.locator('.radio-history tr')
    expect(rows).to_have_count(2)
    song = rows.filter(has=page.locator(f'[href="/track/recording/{current["recording_id"]}"]'))
    expect(song).to_have_count(1)
    expect(song.locator('.like-btn')).to_have_attribute('aria-pressed', 'true')
    expect(song.locator('.pl-play')).to_have_attribute('data-radio-position', '0')
    page.reload()
    expect(page.locator('.radio-history tr')).to_have_count(2)
    expect(page.locator('.radio-history tr').first.locator('.like-btn')).to_have_attribute('aria-pressed', 'true')
    page.locator('.radio-session').screenshot(
        path=Path(request.config.getoption('output')) / 'radio-reassociated-history.png')


@pytest.mark.parametrize('history_case', ['repeat', 'removed'])
def test_stale_song_play_uses_saved_position_after_history_diverges(page, radio_ui, request, history_case):
    from yt_playlist.web.radio_projection import saved_view

    api = radio_ui
    api.ready['playlist_id'] = api.ready['local_id']
    show_session(page, api)
    browser_errors = []
    page.on('pageerror', lambda error: browser_errors.append(error.stack))
    chosen = api.tracks[3]
    heard = [*api.tracks[:2], api.tracks[0], *api.tracks[2:4]] if history_case == 'repeat' else [
        api.tracks[0], api.tracks[8], *api.tracks[1:4]]
    updated = saved_view({**api.ready, 'tracks': api.tracks[:4], 'position': 3, 'furthest': 3, 'heard': heard,
        'directions': {'slots': api.ready['directions'], 'active': 0, 'menu_id': 'visible-streams'}}, active=True)
    resumes = []
    page.evaluate('''() => {
        window.historyPlays = [];
        window.playbackController.play = async entries => {
            window.historyPlays.push(entries);
            window.dispatchEvent(new CustomEvent('playback-state', {
                detail: {entry: entries[0], paused: false, starting: false, index: 0, length: entries.length}
            }));
            return true;
        };
    }''')

    def select(route):
        # Playback consumed the clicked song before this old menu request arrived.
        api.state = updated
        api.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
            session=updated, tracks=updated['history'])
        route.fulfill(json={'ok': False, 'stale': True})

    def resume(route):
        data = route.request.post_data_json
        resumes.append(data)
        track = api.state['tracks'][data['position']]
        route.fulfill(json={'ok': True, **api.state, 'entries': [{
            'source': 'youtube', 'videoId': track['video_id'], 'recordingId': track['recording_id'],
            'recordingKey': track['key'], 'title': track['title'], 'artist': track['artist'],
            'playlistId': api.state['playlist_id'], 'occurrenceId': data['position'] + 1,
            'radio': {'episode_id': api.state['episode_id']}}]})

    page.route('**/radio/select', select)
    page.route('**/radio/resume', resume)
    page.locator('.radio-direction[data-slot="0"] .radio-proposed-art').nth(2).click()
    page.wait_for_function('window.historyPlays.length === 1')
    assert resumes[0]['position'] == 3
    assert page.evaluate('window.historyPlays[0][0].recordingId') == chosen['recording_id']
    expect(page.locator('.radio-song-pending:visible')).to_have_count(0)
    history = page.locator('.radio-history tr')
    expect(history).to_have_count(5)
    expect(history.last.locator('.pl-play')).to_have_attribute('data-radio-position', '3')
    if history_case == 'removed':
        expect(history.nth(1).locator('.pl-play')).to_be_disabled()
        expect(history.nth(1).locator('.pl-play')).to_have_attribute('title', 'No longer in this session')
    else:
        expect(history.nth(2).locator('.pl-play')).to_have_attribute('data-radio-position', '0')
        history.nth(2).locator('.pl-play').click(force=True)
        page.wait_for_function('window.historyPlays.length === 2')
        assert resumes[-1]['position'] == 0
        assert page.evaluate('window.historyPlays[1][0].recordingId') == api.tracks[0]['recording_id']
    page.locator('.radio-session').screenshot(
        path=Path(request.config.getoption('output')) / f'radio-history-{history_case}.png')
    assert not browser_errors, browser_errors


@pytest.mark.parametrize('width', [1440])
def test_stream_artwork_hover_keyboard_play_and_metadata_links(page, radio_ui, tmp_path, request, width):
    api = radio_ui
    page.set_viewport_size({'width': width, 'height': 1000})
    show_session(page, api)
    page.route('**/radio/select', lambda route: route.fulfill(json={'ok': True, **api.state}))
    branch = page.locator('.radio-direction[data-slot="0"]')
    row = branch.locator('.radio-proposed-track').nth(2)
    button = row.get_by_role('button', name='Play Night frequency 4 by Artist 4 in stream 1', exact=True)
    button.scroll_into_view_if_needed()
    button.hover()
    expect(button.locator('.radio-proposed-play')).to_have_css('opacity', '1')
    icon = button.locator('.radio-proposed-play svg')
    assert icon.bounding_box()['width'] >= 24
    expect(icon).to_have_css('stroke', 'none')
    song_url = urlsplit(row.locator('.radio-proposed-song').get_attribute('href'))
    assert song_url.path == '/track/recording/4'
    expect(row.locator('.radio-proposed-artist a')).to_have_attribute('href', '/artist?artist_id=4')
    expect(row.locator('.radio-proposed-info a')).to_have_count(2)
    expect(row.locator('.radio-proposed-info')).to_have_text(re.compile(r'^\s*Night frequency 4\s*Artist 4\s*$'))
    expect(page.locator('.radio-direction .radio-proposed-album')).to_have_count(0)
    output = request.config.getoption('output')
    page.locator('.radio-session').screenshot(
        path=(Path(output) if output else tmp_path) / f'stream-song-play-{width}.png')
    page.mouse.move(0, 0)
    button.focus()
    expect(button.locator('.radio-proposed-play')).to_have_css('opacity', '1')
    with page.expect_request('**/radio/select') as selection:
        button.press('Enter')
    assert selection.value.post_data_json == {
        'proposal_id': 'direction0', 'menu_id': 'visible-streams',
        'recording_key': api.tracks[3]['key'],
    }
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


@pytest.mark.parametrize('source_failure', [False, True], ids=['starts', 'retry-after-source-failure'])
def test_stream_song_play_dispatches_the_selected_saved_occurrence(page, radio_ui, source_failure):
    api = radio_ui
    show_session(page, api)
    chosen = api.tracks[3]
    entry = {'source': 'youtube', 'videoId': chosen['video_id'], 'playlistId': 1,
             'occurrenceId': 27, 'recordingId': chosen['recording_id'],
             'radio': {'episode_id': api.state['episode_id']}}
    plays = []
    selections = []
    messages = []
    page.on('console', lambda message: messages.append(message.text) if message.type in ('warning', 'error', 'debug') else None)
    remote = {'sequence': 0, 'playing': None}
    source = {'available': not source_failure}

    def select(route):
        selections.append(route.request.post_data_json)
        assert route.request.post_data_json['recording_key'] == chosen['key']
        route.fulfill(json={'ok': True, **api.state, 'entries': [entry]})

    def play(route):
        plays.append(route.request.post_data_json['url'])
        remote['playing'] = {'video_id': chosen['video_id'], 'playback_id': 'stream-play',
                             'paused': False, 'output_ready': True, 'queue_entry': entry}
        api.playing = remote['playing']
        route.fulfill(json={'ok': True, 'playback_id': 'stream-play'})

    def observe(route):
        remote['sequence'] += 1
        route.fulfill(json={'connected': True, 'seen_at': remote['sequence'],
                            'playing': remote['playing'], 'last_end': None})

    def resolve(route):
        if source['available']:
            route.fulfill(json={'entry': entry})
        else:
            route.fulfill(status=503, json={'detail': 'Source temporarily unavailable'})

    page.route('**/radio/select', select)
    page.route('**/playback/playlist/1/27*', resolve)
    page.route('**/play', play)
    page.route('**/bridge/track-end', observe)
    button = page.locator('.radio-direction[data-slot="0"] .radio-proposed-track').nth(2).locator('.radio-proposed-art')
    button.click()
    if source_failure:
        expect(button).to_have_attribute('aria-label',
                                         'Retry playing Night frequency 4 by Artist 4 in stream 1')
        expect(page.locator('.radio-song-pending:visible')).to_have_count(0)
        expect(page.locator('.radio-queue-status:visible').first).not_to_have_text('Starting…')
        assert plays == []
        source['available'] = True
        button.click()
    try:
        page.wait_for_function('''() => {
            const state = window.playbackController.state();
            return state?.entry.occurrenceId === 27 && !state.paused && !state.starting;
        }''', timeout=5000)
    except PlaywrightTimeoutError:
        pytest.fail(str({'plays': plays, 'selections': selections,
                         'state': page.evaluate('window.playbackController.state()'),
                         'radio_flags': page.evaluate('''() => {
                             const radio = Alpine.$data(document.querySelector('.radio-home'));
                             return {busy: radio.busy, switchSending: radio.switchSending,
                               pendingSong: radio.pendingSong, switchChoice: radio.switchChoice};
                         }'''), 'messages': messages, 'errors': api.errors}))
    assert plays == ['https://music.youtube.com/watch?v=radio3']


def test_rapid_song_clicks_keep_latest_choice_and_reconcile_removed_song(page, radio_ui):
    api = radio_ui
    show_session(page, api)
    pending = []

    def select(route):
        pending.append(route)
        if len(pending) == 2:
            api.state = {**api.state, 'directions': [
                {**branch, 'tracks': [song for song in branch['tracks'] if song['video_id'] != 'radio5']}
                if branch['slot'] == 2 else branch for branch in api.state['directions']]}
            route.fulfill(json={'ok': False, 'stale': True,
                'reason': 'That song left the stream. Choose a current song.'})

    page.route('**/radio/select', select)
    first = page.locator('.radio-direction[data-slot="1"] .radio-proposed-art').nth(1)
    latest = page.locator('.radio-direction[data-slot="2"] .radio-proposed-art').nth(2)
    with page.expect_request('**/radio/select'):
        first.click()
    latest.click()
    assert len(pending) == 1
    assert pending[0].request.post_data_json['recording_key'] == api.tracks[3]['key']
    with page.expect_response(lambda response: response.url.endswith('/radio/select')
                             and response.request.post_data_json.get('recording_key') == api.tracks[5]['key']):
        pending[0].fulfill(json={'ok': True, **api.state})
    assert len(pending) == 2
    assert pending[1].request.post_data_json == {
        'proposal_id': 'direction2', 'menu_id': 'visible-streams',
        'recording_key': api.tracks[5]['key']}
    expect(page.locator('.radio-proposed-track.is-pending')).to_have_count(0)
    expect(page.locator('.radio-proposed-track.is-skipping')).to_have_count(0)
    expect(page.locator('.radio-song-pending:visible')).to_have_count(0)
    expect_stream(page, 0, 'radio1')
    assert len(pending) == 2


def expect_stream(page, slot, lead):
    active = page.locator(f'.radio-direction[data-slot="{slot}"]')
    expect(page.locator('.radio-direction-heading[aria-pressed="true"]')).to_have_count(1)
    expect(active.locator('.radio-direction-heading')).to_have_attribute('aria-pressed', 'true')
    expect(active.locator(f'.radio-proposed-track[data-video-id="{lead}"] .radio-saved-dot')).to_be_visible()
    expect(active.locator(f'.radio-proposed-track[data-video-id="{lead}"] .radio-proposed-art')).to_be_enabled()
    expect(page.locator('.radio-selection-error')).to_have_count(0)
    assert page.evaluate('Alpine.$data(document.querySelector(".radio-home")).state.tracks.slice(0, 2)'
                         '.map(song => song.video_id)') == ['radio0', lead]


def publish_stream(api, slot, *, lead_changed=False, committed=False):
    directions = [dict(branch, active=branch['slot'] == (slot if committed else 0))
                  for branch in api.state['directions']]
    branch = directions[slot]
    branch['id'] = 'renewed-proposal'
    if lead_changed:
        branch['tracks'] = api.tracks[9:12]
    tracks = [api.tracks[0], *branch['tracks']] if committed else api.state['tracks']
    api.state = {**api.state, 'menu_id': 'renewed-menu', 'directions': directions, 'tracks': tracks}


@pytest.mark.parametrize('lead_changed', [False, True], ids=['visible-choice-kept', 'visible-choice-gone'])
def test_stale_stream_selection_reconciles_with_current_menu(page, radio_ui, lead_changed):
    api = radio_ui
    show_session(page, api)
    requests = []

    def select(route):
        requests.append(route.request.post_data_json)
        if len(requests) == 1:
            publish_stream(api, 1, lead_changed=lead_changed)
            route.fulfill(json={'ok': False, 'stale': True})
        else:
            publish_stream(api, 1, committed=True)
            route.fulfill(json={'ok': True, **api.state})

    page.route('**/radio/select', select)
    page.locator('.radio-direction[data-slot="1"] .radio-direction-heading').click()
    page.wait_for_function('!Alpine.$data(document.querySelector(".radio-home")).switchSending')
    expected = [{'proposal_id': 'direction1', 'menu_id': 'visible-streams'}]
    if lead_changed:
        expect_stream(page, 0, 'radio1')
        expect(page.locator('.radio-direction[data-slot="1"] [data-video-id="radio9"]')).to_be_visible()
    else:
        expected.append({'proposal_id': 'renewed-proposal', 'menu_id': 'renewed-menu'})
        expect_stream(page, 1, 'radio2')
    assert requests == expected


@pytest.mark.parametrize('committed', [False, True], ids=['before-commit', 'after-commit'])
def test_lost_stream_response_reads_status_without_replaying(page, radio_ui, committed):
    api = radio_ui
    show_session(page, api)
    requests = []
    status_reads = []

    def select(route):
        requests.append(route)

    def status(route):
        status_reads.append(api.state['menu_id'])
        route.fulfill(json=api.state)

    page.route('**/radio/select', select)
    page.route('**/radio/status', status)
    heading = page.locator('.radio-direction[data-slot="1"] .radio-direction-heading')
    with page.expect_request('**/radio/select'):
        heading.click()
    expect(heading).to_have_attribute('aria-busy', 'true')
    expect_stream(page, 0, 'radio1')
    if committed:
        publish_stream(api, 1, committed=True)
    with page.expect_response('**/radio/status'):
        requests[0].abort('failed')
    page.wait_for_function('!Alpine.$data(document.querySelector(".radio-home")).switchSending')
    slot, lead = (1, 'radio2') if committed else (0, 'radio1')
    expect_stream(page, slot, lead)
    assert status_reads and status_reads[-1] == api.state['menu_id']
    page.reload()
    expect_stream(page, slot, lead)
    assert [route.request.post_data_json for route in requests] == [
        {'proposal_id': 'direction1', 'menu_id': 'visible-streams'}]
