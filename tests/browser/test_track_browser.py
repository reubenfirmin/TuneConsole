"""Track actions and navigation through the desktop detail page."""
from pathlib import Path
import re

import pytest
from playwright.sync_api import expect
from tests.browser.playback_socket import mock_playback

from tests.browser.test_song_actions_browser import song_app  # noqa: F401 - shared fixture
from tests.test_rating_capture import eventually


@pytest.mark.parametrize('initial', ['INDIFFERENT'])
def test_track_page_receives_a_rating_changed_while_it_was_loading(song_app, page, request, initial):
    from yt_playlist.library.ratings import record_observations

    store = song_app['store']
    recording = store.tracks.recording_for_source('owned-song')
    record_observations(store, song_app['main_id'], {'owned-song': initial}, source='api', now=10)
    errors, pending = [], {}
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    # Retained queue context only: this does not dispatch or play any audio.
    with page.expect_response(lambda response: response.url.endswith(f'/recording/{recording}/rating')):
        page.evaluate('''entry => window.dispatchEvent(new CustomEvent('playback-state', {
          detail: {entry, paused: true}
        }))''', {'recordingId': recording, 'videoId': 'owned-song',
                'title': 'Owned Song', 'artist': 'Artist & Friends'})
    player_heart = page.locator('.global-now-playing .hs-heart')
    expect(player_heart).to_have_attribute('aria-pressed', str(initial == 'LIKE').lower())

    def hold_page(route):
        pending.update(route=route, response=route.fetch())
        page.evaluate('window.trackPageHeld = true')

    page.route(f"**/track/recording/{recording}", hold_page)
    page.locator('.global-now-playing .hs-now-title').click(no_wait_after=True)
    expect(page.locator('#app-page')).to_have_attribute('aria-busy', 'true')
    page.wait_for_function('window.trackPageHeld === true')
    assert pending
    with page.expect_response(lambda response: response.url.endswith('/rating')
                              and response.request.method == 'POST'):
        player_heart.click()
    page.wait_for_function('Alpine.$data(document.querySelector(".global-now-playing")).ratingTail === null')
    expected = 'false' if initial == 'LIKE' else 'true'
    expect(player_heart).to_have_attribute('aria-pressed', expected)
    assert store.tracks.recording_rating_status(recording) == ('INDIFFERENT' if initial == 'LIKE' else 'LIKE')
    pending['route'].fulfill(response=pending['response'])

    header_heart = page.locator('.track-heart')
    version_heart = page.locator('#track-variants .like-btn')
    expect(header_heart).to_have_attribute('aria-pressed', expected)
    expect(version_heart).to_have_attribute('aria-pressed', expected)
    expect(player_heart).to_have_attribute('aria-pressed', expected)
    page.screenshot(path=Path(request.config.getoption('output')) / f'track-loaded-heart-{initial}.png',
                    full_page=True)
    # Both existing page controls continue to share the current-song mutation.
    for heart in (header_heart, version_heart):
        expected = 'false' if expected == 'true' else 'true'
        heart.click()
        expect(header_heart).to_have_attribute('aria-pressed', expected)
        expect(version_heart).to_have_attribute('aria-pressed', expected)
        expect(player_heart).to_have_attribute('aria-pressed', expected)
        page.wait_for_function('Alpine.$data(document.querySelector(".global-now-playing")).ratingTail === null')
    assert not errors, errors


@pytest.mark.parametrize('initial,outcome', [
    ('INDIFFERENT', 'confirmed'),
    ('LIKE', 'rejected'),
], ids=['indifferent-confirmed', 'like-rejected'])
def test_track_page_reconciles_a_pending_player_rating_after_navigation(song_app, page, request, initial, outcome):
    from yt_playlist.library.ratings import record_observations

    store = song_app['store']
    recording = store.tracks.recording_for_source('owned-song')
    record_observations(store, song_app['main_id'], {'owned-song': initial}, source='api', now=10)
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    with page.expect_response(lambda response: response.url.endswith(f'/recording/{recording}/rating')):
        page.evaluate('''entry => window.dispatchEvent(new CustomEvent('playback-state', {
          detail: {entry, paused: true}
        }))''', {'recordingId': recording, 'videoId': 'owned-song',
                'title': 'Owned Song', 'artist': 'Artist & Friends'})
    player = page.locator('.global-now-playing .hs-heart')
    expect(player).to_have_attribute('aria-pressed', str(initial == 'LIKE').lower())
    pending = []

    def hold_write(route):
        if route.request.method == 'POST':
            pending.append(route)
        else:
            route.continue_()

    page.route(f'**/track/recording/{recording}/rating', hold_write)
    with page.expect_request(lambda request: request.url.endswith('/rating') and request.method == 'POST'):
        player.click()
    desired = 'INDIFFERENT' if initial == 'LIKE' else 'LIKE'
    expect(player).to_have_attribute('aria-pressed', str(desired == 'LIKE').lower())
    assert len(pending) == 1
    assert store.tracks.recording_rating_status(recording) == initial
    page.locator('.global-now-playing .hs-now-title').click()
    expect(page.locator('h1')).to_have_text('Owned Song')
    expect(page.locator('#app-page')).not_to_have_attribute('aria-busy', 'true')
    hearts = [page.locator('.track-heart'), page.locator('#track-variants .like-btn'), player]
    for heart in hearts:
        expect(heart).to_have_attribute('aria-pressed', str(desired == 'LIKE').lower())

    if outcome == 'rejected':
        pending[0].fulfill(json={'ok': False})
    else:
        confirmed = pending[0].fetch()
        assert confirmed.ok and confirmed.json()['ok']
        if outcome == 'response-lost':
            pending[0].abort('failed')
        else:
            pending[0].fulfill(response=confirmed)
    page.wait_for_function('Alpine.$data(document.querySelector(".global-now-playing")).ratingTail === null')
    expected = desired
    for heart in hearts:
        expect(heart).to_have_attribute('aria-pressed', str(expected == 'LIKE').lower())
    assert len(pending) == 1, 'Navigation or a lost response must not replay the rating write'
    if outcome == 'rejected':
        # Keep the chosen heart visible and retry only after reading current
        # state. A temporary failed capture must not discard the action.
        assert store.tracks.recording_rating_status(recording) == initial
        page.unroute(f'**/track/recording/{recording}/rating', hold_write)
    page.wait_for_function("JSON.parse(localStorage.getItem('tuneconsole-rating-captures')).every(action => action.captured)")
    assert store.tracks.recording_rating_status(recording) == expected
    page.screenshot(path=Path(request.config.getoption('output')) / f'pending-heart-{initial}-{outcome}.png',
                    full_page=True)


@pytest.mark.parametrize('matching_recording', [True])
def test_track_info_validates_search_hearts_after_a_recording_merge(song_app, page, request, matching_recording):
    from urllib.parse import parse_qs
    from yt_playlist.rec import choice_evidence, search_choices

    store = song_app['store']
    original = store.tracks.recording_for_source('owned-song')
    store.tracks.upsert_track('confirmed-copy', 'Owned Song', 'Artist & Friends', duration_s=180)
    store.tracks.upsert_track('different-song', 'Different Song', 'Another Artist', duration_s=180)
    copy = store.tracks.recording_for_source('confirmed-copy')
    other = store.tracks.recording_for_source('different-song')
    assert original != copy
    offer = search_choices.choose(store, original, 'track-info-first', 90)
    search_choices.choose(store, copy, 'track-info-second', 91)
    store.tracks.associate_youtube_item('owned-song', copy, source='test-confirmed-match',
        evidence={'same_recording': True}, now=95, same_recording=True)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1000})
    recording = original if matching_recording else other
    page.goto(f"{song_app['base']}/track/recording/{recording}")
    if matching_recording:
        expect(page).to_have_url(f"{song_app['base']}/track/recording/{copy}")
    # Controlled retained player context from before matching; this starts no audio.
    page.evaluate('''entry => { window.playbackController.state = () => ({entry, paused: true}); }''',
                  {'recordingId': original, 'listeningChoice': offer})
    heart = page.locator('.track-heart')
    with page.expect_request(lambda request: request.url.endswith('/rating') and request.method == 'POST') as captured:
        heart.click()
    expect(heart).to_have_attribute('aria-pressed', 'true')
    assert parse_qs(captured.value.post_data)['listening_choice'] == [offer]
    eventually(lambda: store.tracks.repository.recording_rating_status(copy if matching_recording else other) == 'LIKE')
    expected = dict(days=1, sessions=2, songs_played=0, finished=0, skipped=0, liked=int(matching_recording))
    eventually(lambda: choice_evidence.compile_report(store, 101)['intent']['rows']['search'] == expected)
    row = choice_evidence.compile_report(store, 101)['intent']['rows']['search']
    assert row == expected
    assert not errors, errors
    page.screenshot(path=Path(request.config.getoption('output')) / f'search-heart-matched-{matching_recording}.png')


def test_local_thumbnails_render_available_and_unavailable_files_and_play(song_app, page, tmp_path, request):
    import wave

    from yt_playlist.library.local_music import file_revision

    audio = tmp_path / 'available.wav'
    with wave.open(str(audio), 'wb') as sound:
        sound.setparams((1, 1, 8000, 0, 'NONE', ''))
        sound.writeframes(bytes([128]) * 8000 * 8)
    offline = tmp_path / 'disconnected'
    music = song_app['app'].state.local_music
    with music.lock:
        music._publish({
            'folders': {str(tmp_path): {'available': True, 'indexed': 1},
                        str(offline): {'available': False, 'indexed': 1}},
            'files': {
                'available-file': {'root': str(tmp_path), 'file': audio.name,
                                   'revision': file_revision(audio.stat()), 'title': 'Available song',
                                   'artist': 'Artist', 'album': '', 'duration': 8, 'tagged': True},
                'unavailable-file': {'root': str(offline), 'file': 'missing.wav',
                                     'revision': [0, 0, 0, 0, 0], 'title': 'Unavailable song',
                                     'artist': 'Artist', 'album': '', 'duration': 8, 'tagged': True},
            },
        })
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    response = page.goto(song_app['base'] + '/library/local')
    assert response.ok
    rows = page.locator('.local-track-table tbody tr')
    expect(rows).to_have_count(2)
    available = rows.filter(has=page.get_by_text('Available song', exact=True))
    unavailable = rows.filter(has=page.get_by_text('Unavailable song', exact=True))
    expect(unavailable.locator('.entity-thumbnail [aria-label="File unavailable"]')).to_be_visible()
    expect(unavailable.locator('.local-track-play')).to_have_count(0)
    assert unavailable.get_attribute('data-mixed-tracks') is None
    for row in (available, unavailable):
        art = row.locator('.entity-thumbnail.art-track')
        expect(art.locator('.entity-thumbnail-placeholder')).to_be_visible()
        bounds = art.bounding_box()
        assert bounds['width'] / bounds['height'] == pytest.approx(1, abs=.01)
    available.hover()
    play = available.get_by_role('button', name='Play Available song', exact=True)
    expect(play).to_have_css('opacity', '1')
    page.screenshot(path=Path(request.config.getoption('output')) / 'local-thumbnail-file-states.png')
    play.click()
    page.wait_for_function('''() => [...document.querySelectorAll('audio')].some(
        audio => !audio.paused && audio.currentTime > 0 && audio.currentSrc.includes('/local-audio/available-file'))''')
    assert page.evaluate('window.playbackController.state().entry.localId') == 'available-file'
    assert not errors, errors


def test_heart_waits_for_a_recording_match(song_app, page, tmp_path, request):
    from yt_playlist.library.local_music import file_revision
    from yt_playlist.util.navigation import track_url

    preview = {'video_id': 'unmatched-preview', 'title': 'Unmatched song', 'artist': 'Artist'}
    page.goto(song_app['base'] + track_url(preview))
    expect(page.get_by_role('button', name='Like', exact=True)).to_have_count(0)

    audio = tmp_path / 'song.mp3'
    audio.write_bytes(b'controlled local audio')
    row = {'title': 'Unmatched song', 'artist': 'Artist', 'album': '', 'duration': 180,
           'tagged': True, 'root': str(tmp_path), 'file': audio.name,
           'revision': file_revision(audio.stat())}
    music = song_app['app'].state.local_music
    snapshot = {'folders': {str(tmp_path): {'available': True, 'indexed': 1}},
                'files': {'unmatched-file': row}}
    with music.lock:
        music._publish(snapshot)
    page.goto(song_app['base'] + '/track/unmatched-file')
    expect(page.get_by_role('heading', name='Unmatched song', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Like', exact=True)).to_have_count(0)
    page.screenshot(path=Path(request.config.getoption('output')) / 'unmatched-track-heart.png')

    matched = {**row, 'identification': {'verified': True,
               'recording_id': '11111111-1111-4111-8111-111111111111',
               'title': 'Matched song', 'artist': 'Artist'}}
    with music.lock:
        music._publish({**snapshot, 'files': {'unmatched-file': matched}})
    page.goto(song_app['base'] + '/track/unmatched-file')
    like = page.get_by_role('button', name='Like', exact=True)
    expect(like).to_be_visible()
    like.click()
    expect(like).to_have_attribute('aria-pressed', 'true')
    page.reload()
    expect(like).to_have_attribute('aria-pressed', 'true')
    page.screenshot(path=Path(request.config.getoption('output')) / 'matched-track-heart.png')

    # An ordinary YouTube recording does not require a MusicBrainz identifier.
    page.goto(song_app['base'] + '/track/owned-song')
    expect(like).to_be_visible()
    like.click()
    expect(like).to_have_attribute('aria-pressed', 'true')
    eventually(lambda: ('owned-song', 'LIKE') in song_app['main'].rated)


@pytest.mark.parametrize('initial', ['INDIFFERENT', 'LIKE'])
def test_track_reload_with_html_rendered_before_rating_was_saved(song_app, page, initial):
    from yt_playlist.library.ratings import record_observations

    store = song_app['store']
    recording = store.tracks.recording_for_source('owned-song')
    record_observations(store, song_app['main_id'], {'owned-song': initial}, source='api', now=10)
    url = f"{song_app['base']}/track/recording/{recording}"
    stale = page.request.get(url)
    assert stale.ok
    page.goto(url)
    heart = page.locator('.track-heart')
    expect(heart).to_have_attribute('aria-pressed', str(initial == 'LIKE').lower())
    heart.click()
    page.evaluate('window.tcRatings.flush()')
    saved = 'LIKE' if initial == 'INDIFFERENT' else 'INDIFFERENT'
    assert store.tracks.recording_rating_status(recording) == saved
    assert page.evaluate("JSON.parse(localStorage.getItem('tuneconsole-rating-captures'))") == []

    # Reload took its snapshot before the write, but mounts after the old page
    # received confirmation and removed the pending click from local storage.
    page.route(url, lambda route: route.fulfill(response=stale), times=1)
    page.reload()
    for button in (heart, page.locator('#track-variants .like-btn')):
        expect(button).to_have_attribute('aria-pressed', str(saved == 'LIKE').lower())


def test_metadata_copies_share_hearts_in_rows_and_details(song_app, page, tmp_path, request):
    from yt_playlist.library.local_music import file_revision
    from yt_playlist.library.ratings import record_observations

    store = song_app['store']
    main = song_app['main_id']
    record_observations(store, main, {'owned-song': 'LIKE'}, source='sync', now=10)
    audio = tmp_path / 'copy.mp3'
    audio.write_bytes(b'controlled local audio')
    music = song_app['app'].state.local_music
    with music.lock:
        music._publish({'folders': {str(tmp_path): {'available': True, 'indexed': 1}}, 'files': {'metadata-copy': {
            'root': str(tmp_path), 'file': audio.name, 'revision': file_revision(audio.stat()),
            'title': 'Owned Song', 'artist': 'Artist & Friends', 'duration': 181, 'tagged': True,
            'identification': {'verified': True, 'recording_id': '11111111-1111-4111-8111-111111111111',
                               'title': 'Owned Song', 'artist': 'Artist & Friends'},
        }}})
    recording = store.tracks.recording_for_source('metadata-copy')
    assert store.tracks.recording_for_source('owned-song') == recording
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(song_app['base'] + '/track/metadata-copy')
    heart = page.locator('.track-heart')
    copies = page.locator('#track-variants .like-btn')
    expect(heart).to_have_attribute('aria-pressed', 'true')
    expect(copies).to_have_count(2)
    for index in range(2):
        expect(copies.nth(index)).to_have_attribute('aria-pressed', 'true')
    with page.expect_response(lambda r: r.url.endswith(f'/recording/{recording}/rating') and r.request.method == 'POST'):
        copies.first.click()
    expect(heart).to_have_attribute('aria-pressed', 'false')
    for index in range(2):
        expect(copies.nth(index)).to_have_attribute('aria-pressed', 'false')
    page.goto(song_app['base'] + '/track/owned-song')
    assert page.request.get(f'{song_app["base"]}/track/recording/{recording}/rating').json()['status'] == 'INDIFFERENT', {
        'browser': page.evaluate("localStorage.getItem('tuneconsole-rating-captures')"),
        'journal': list(store.choice_capture.file.rows(kind='recording_rating')),
        'ratings': [dict(row) for row in store.conn.execute('SELECT * FROM item_ratings')],
        'errors': errors,
    }
    expect(heart).to_have_attribute('aria-pressed', 'false')
    heart.click()
    expect(heart).to_have_attribute('aria-pressed', 'true')
    page.goto(song_app['base'] + '/library/local')
    expect(page.locator('.local-track-table .like-btn')).to_have_attribute('aria-pressed', 'true')
    expect(page.locator('main')).to_have_css('opacity', '1')
    page.screenshot(path=Path(request.config.getoption('output')) / 'metadata-copy-hearts.png', full_page=True)
    assert not errors


def test_confirmed_copies_share_persisted_track_info_rating(song_app, page, tmp_path, request):
    from yt_playlist.library.local_music import file_revision
    from yt_playlist.library.ratings import record_observations

    store = song_app['store']
    music = song_app['app'].state.local_music
    audio = tmp_path / 'song.mp3'
    audio.write_bytes(b'controlled local audio')
    with music.lock:
        music._publish({'folders': {str(tmp_path): {'available': True}}, 'files': {'matched-copy': {
            'root': str(tmp_path), 'file': audio.name, 'revision': file_revision(audio.stat()),
            'title': 'Owned Song', 'artist': 'Artist & Friends', 'duration': 180, 'tagged': True,
            'identification': {'verified': True, 'recording_id': '11111111-1111-4111-8111-111111111111',
                               'title': 'Owned Song', 'artist': 'Artist & Friends'},
        }}})
    recording = store.tracks.recording_for_source('matched-copy')
    store.tracks.associate_youtube_item('owned-song', recording, source='review',
        evidence={'same_recording': True}, now=20, same_recording=True)
    main = store.accounts.get_master_account().id
    record_observations(store, main, {'owned-song': 'DISLIKE'}, source='sync', now=10)
    source = music.catalog['tracks']['matched-copy']
    assert music.rate('matched-copy', source['recordingReference'], 'DISLIKE', 30)
    eventually(lambda: store.tracks.repository.device_rating('matched-copy') == 'DISLIKE')
    page.goto(f"{song_app['base']}/track/recording/{recording}")
    like = page.get_by_role('button', name='Like', exact=True)
    expect(like).to_have_attribute('aria-pressed', 'false')
    with page.expect_response(lambda response: response.url.endswith('/rating')
                              and response.request.method == 'POST' and response.ok):
        like.click()
    expect(like).to_have_attribute('aria-pressed', 'true')
    page.reload()
    expect(like).to_have_attribute('aria-pressed', 'true')
    with page.expect_response(lambda response: response.url.endswith('/rating')
                              and response.request.method == 'POST' and response.ok):
        like.click()
    expect(like).to_have_attribute('aria-pressed', 'false')
    page.reload()
    expect(like).to_have_attribute('aria-pressed', 'false')
    assert store.tracks.item_rating(main, 'owned-song')['status'] == 'INDIFFERENT'
    removed = page.request.post(song_app['base'] + '/setup/local-music/remove', form={'folder': str(tmp_path)})
    assert removed.ok
    page.reload()
    with page.expect_response(lambda response: response.url.endswith('/rating')
                              and response.request.method == 'POST' and response.ok):
        like.click()
    expect(like).to_have_attribute('aria-pressed', 'true')
    page.reload()
    expect(like).to_have_attribute('aria-pressed', 'true')
    assert store.tracks.item_rating(main, 'owned-song')['status'] == 'LIKE'
    assert store.tracks.repository.device_rating('matched-copy') == 'LIKE'
    expect(page.locator('main')).to_have_css('opacity', '1')
    page.screenshot(path=Path(request.config.getoption('output')) / 'confirmed-copy-rating.png', full_page=True)


@pytest.mark.parametrize('width', [1440])
def test_table_heart_waits_for_a_recording_match(song_app, page, tmp_path, request, width):
    from yt_playlist.library.local_music import file_revision

    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    audio = tmp_path / 'song.mp3'
    audio.write_bytes(b'controlled local audio')
    row = {'title': 'Sia - Chandelier', 'artist': '', 'album': '', 'duration': 216,
           'tagged': True, 'root': str(tmp_path), 'file': audio.name,
           'revision': file_revision(audio.stat())}
    music = song_app['app'].state.local_music
    snapshot = {'folders': {str(tmp_path): {'available': True, 'indexed': 1}},
                'files': {'unmatched-table-file': row}}
    with music.lock:
        music._publish(snapshot)
    page.set_viewport_size({'width': width, 'height': 900})
    page.route('**/library/local**', lambda route: (
        lambda resp: route.fulfill(response=resp, body=resp.body().replace(b'every 4s', b'every 150ms'))
    )(route.fetch()))
    try:
        page.goto(song_app['base'] + '/library/local')
        table_row = page.locator('.local-track-table tbody tr')
        expect(table_row).to_contain_text('Sia - Chandelier')
        expect(table_row.locator('.like-btn')).to_have_count(0)
        expect(table_row.locator('.local-track-play')).to_be_visible()
        expect(page.locator('main')).to_have_css('opacity', '1')
        page.screenshot(path=Path(request.config.getoption('output')) / f'unmatched-table-heart-{width}.png')

        matched = {**row, 'identification': {'verified': True,
                   'recording_id': '11111111-1111-4111-8111-111111111111',
                   'title': 'Chandelier', 'artist': 'Sia'}}
        with music.lock:
            music._publish({**snapshot, 'files': {'unmatched-table-file': matched}})
        # The existing table refresh must reveal the newly working control.
        heart = table_row.locator('.like-btn')
        expect(heart).to_be_visible(timeout=10000)
        page.unroute('**/library/local**')
        with page.expect_response(lambda response: '/rating' in response.url and response.request.method == 'POST') as rated:
            heart.click()
        assert rated.value.ok and rated.value.json().get('ok'), rated.value.text()
        expect(heart).to_have_attribute('aria-pressed', 'true')
        page.reload()
        expect(heart).to_have_attribute('aria-pressed', 'true')
        expect(page.locator('main')).to_have_css('opacity', '1')
        page.screenshot(path=Path(request.config.getoption('output')) / f'matched-table-heart-{width}.png')
        assert not errors, errors
    finally:
        page.unroute_all(behavior='ignoreErrors')


def test_track_info_does_not_attribute_recording_identification_to_youtube(song_app, page):
    reference = 'b6e98506-5896-47ba-8a99-af2dd8cebb18'
    store = song_app['store']
    recording = store.tracks.track_detail('owned-song')['recording_id']
    store.tracks.edit_recording_relationships('owned-song', 'confirm_musicbrainz_recording',
                                               now=20, expected_recording=recording,
                                               reference=reference, candidate=None)
    page.goto(f"{song_app['base']}/track/owned-song")
    variants = page.locator('#track-variants')
    expect(variants.get_by_role('columnheader', name='MB ID')).to_be_visible()
    expect(variants.locator('.track-variant-musicbrainz a')).to_have_count(0)
    expect(variants.locator('form, input, select')).to_have_count(0)
    page.reload()
    expect(variants.locator('.track-variant-musicbrainz a')).to_have_count(0)


@pytest.mark.parametrize('width', [1440])
@pytest.mark.parametrize('link_kind', ['both', 'metadata'])
def test_track_unlink_separates_local_audio_without_changing_identification(
        song_app, page, tmp_path, request, width, link_kind):
    from yt_playlist.library.local_music import file_revision

    store = song_app['store']
    music = song_app['app'].state.local_music
    reference = '11111111-1111-4111-8111-111111111111'
    audio = tmp_path / 'recording.mp3'
    audio.write_bytes(b'controlled audio')
    revision = file_revision(audio.stat())
    identification = {'verified': True, 'recording_id': reference,
                      'title': 'Owned Song', 'artist': 'Artist & Friends', 'release_details': []}
    row = {'title': 'Owned Song', 'artist': 'Artist & Friends', 'album': '', 'duration': 180,
           'tagged': True, 'root': str(tmp_path), 'file': audio.name, 'revision': revision,
           'identification': identification}
    if link_kind == 'metadata':
        row.pop('identification')
        identification = None
    if link_kind in ('local', 'both'):
        fingerprint = {'algorithm': 'chromaprint-1', 'duration': 180, 'values': list(range(128))}
        row['source_association'] = {'confirmed': True, 'revision': revision, 'video_id': 'owned-song',
                                     'title': row['title'], 'artist': row['artist'],
                                     'local': fingerprint, 'audio': fingerprint}
    with music.lock:
        music._publish({'folders': {str(tmp_path): {'available': True, 'indexed': 1}},
                        'files': {'identified-file': row}})
    recording = store.tracks.recording_for_source('owned-song')
    if link_kind in ('youtube', 'both'):
        store.tracks.edit_recording_relationships('owned-song', 'confirm_musicbrainz_recording',
                                                 now=20, expected_recording=recording,
                                                 reference=reference, candidate=None)
    assert store.tracks.recording_for_source('identified-file') == recording
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(f'{song_app["base"]}/track/owned-song')
    variants = page.get_by_role('table', name='Versions')
    expect(variants.locator('tbody tr')).to_have_count(2)
    expect(variants.get_by_role('button', name='Unlink', exact=True)).to_have_count(0)
    menu = page.get_by_role('menu', name='Song actions')
    page.locator('.track-detail-actions .song-menu-trigger').click()
    expect(menu).to_be_visible()
    expect(menu.get_by_role('menuitem', name='Unlink', exact=True)).to_have_count(0)
    page.keyboard.press('Escape')
    variants.locator('.song-menu-trigger[data-song-context*="source_link"]').click()
    expect(menu.get_by_role('menuitem', name='Unlink', exact=True)).to_be_visible()
    page.screenshot(path=Path(request.config.getoption('output')) / f'track-unlink-{link_kind}-{width}.png',
                    full_page=True)
    menu.get_by_role('menuitem', name='Unlink', exact=True).click()
    expect(variants.locator('tbody tr')).to_have_count(1)
    assert store.tracks.recording_for_source('identified-file') != store.tracks.recording_for_source('owned-song')
    assert music.snapshot['files']['identified-file'].get('identification') == identification
    expect(page.get_by_text('Version details and corrections')).to_have_count(0)
    page.reload()
    expect(variants.locator('tbody tr')).to_have_count(1)
    if link_kind in ('local', 'metadata'):
        page.goto(f'{song_app["base"]}/track/identified-file')
    variants.locator('.song-menu-trigger[data-song-context*="source_link"]').click()
    menu.get_by_role('menuitem', name='Undo unlink', exact=True).click()
    expect(variants.locator('tbody tr')).to_have_count(2)
    assert store.tracks.recording_for_source('identified-file') == store.tracks.recording_for_source('owned-song')
    assert music.snapshot['files']['identified-file'].get('identification') == identification
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


@pytest.mark.parametrize('width', [1440])
def test_variants_and_membership_tables_show_each_known_source(song_app, page, tmp_path, request, width):
    from yt_playlist.library.local_music import file_revision

    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    store = song_app['store']
    store.tracks.upsert_track('owned-song', 'Owned Song', 'Artist & Friends', '', 180,
                             thumbnail='/static/nag/identities.webp')
    recording = store.tracks.recording_for_source('owned-song')
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(song_app['base'] + '/track/owned-song')
    variants = page.get_by_role('table', name='Versions')
    expect(variants.locator('tbody tr')).to_have_count(1)
    playlists = page.get_by_role('table', name='Playlists containing this song')
    assert not errors, errors
    expect(playlists.get_by_role('link', name='Source mix', exact=True)).to_be_visible()
    assert not errors

    reference = '11111111-1111-4111-8111-111111111111'
    files = {}
    for name in ('original.mp3', 'copy.flac'):
        audio = tmp_path / name
        audio.write_bytes(b'controlled audio')
        files[name.replace('.', '-')] = {
            'title': 'Owned Song', 'artist': 'Artist & Friends', 'album': '', 'duration': 180,
            'tagged': True, 'root': str(tmp_path), 'file': name, 'revision': file_revision(audio.stat()),
            'identification': {'verified': True, 'recording_id': reference,
                               'title': 'Owned Song', 'artist': 'Artist & Friends'}}
    music = song_app['app'].state.local_music
    with music.lock:
        music._publish({'folders': {str(tmp_path): {'available': True, 'indexed': 2}}, 'files': files})
    current_recording = store.tracks.recording_for_source('owned-song')
    assert current_recording != recording
    with pytest.raises(ValueError, match='recording changed during the lookup'):
        store.tracks.edit_recording_relationships('owned-song', 'confirm_musicbrainz_recording',
                                                   now=20, expected_recording=recording,
                                                   reference=reference, candidate=None)
    recording = current_recording
    store.tracks.edit_recording_relationships('owned-song', 'confirm_musicbrainz_recording',
                                               now=20, expected_recording=recording,
                                               reference=reference, candidate=None)
    recording = store.tracks.recording_for_source('owned-song')
    store.tracks.upsert_track('another-video', 'Owned Song', 'Artist & Friends', 'Another release', 180,
                             album_browse_id='MPRE_another')
    store.tracks.associate_youtube_item('another-video', recording, source='test',
                                      evidence={'verified': True}, now=21, same_recording=True)
    store.tracks.upsert_track('live-take', 'Owned Song Live', 'Another artist', '', 200)
    store.tracks.edit_recording_relationships('owned-song', 'link', now=22,
                                               kind='live_of', other_video='live-take')
    page.goto(song_app['base'] + '/track/owned-song')
    expect(variants.locator('tbody tr')).to_have_count(5)
    for filename in ('original.mp3', 'copy.flac'):
        source = variants.locator('tr.track-variant-row').filter(has=page.locator(f'.track-variant-variation [title$="{filename}"]'))
        expect(source.locator('.track-variant-variation')).to_have_text('Local')
        expect(source.locator('.track-variant-musicbrainz')).to_have_text(reference)
        expect(source.locator('.pl-thumb')).to_have_attribute('src', '/static/nag/identities.webp')
        expect(source.locator('.unavail')).to_have_count(0)
    expect(variants.get_by_role('link', name=reference, exact=True)).to_have_count(2)
    expect(variants.locator('tr[data-vid]:not([data-vid=""]) .track-variant-musicbrainz a')).to_have_count(0)
    expect(variants.locator('.rownum')).to_have_count(0)
    expect(variants.get_by_role('columnheader', name='Source', exact=True)).to_have_count(0)
    expect(variants.locator('tr.track-variant-row .track-variant-variation')).to_have_count(5)
    expect(variants.locator('tr[data-vid="live-take"] .track-variant-variation')).to_contain_text('Live')
    expect(variants.get_by_role('columnheader', name='Variation')).to_be_visible()
    expect(variants.get_by_role('columnheader', name='MB ID')).to_be_visible()
    expect(page.get_by_text('Version details and corrections')).to_have_count(0)
    expect(playlists.get_by_role('link', name='Source mix', exact=True)).to_be_visible()
    albums = page.get_by_role('table', name='Albums', exact=True)
    expect(albums.get_by_role('link', name='Another release', exact=True)).to_be_visible()
    expect(albums.get_by_role('button', name='Save', exact=True)).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=Path(request.config.getoption('output')) / f'track-variants-{width}.png', full_page=True)
    assert not errors


def test_all_version_albums_keep_links_metadata_and_save_controls(song_app, page, request):
    from tests.track_album_support import seed_version_albums
    from tests.test_collection_web import AlbumClient

    seed_version_albums(song_app)
    remote = AlbumClient(album={'audioPlaylistId': 'PL_LIVE', 'title': 'Live release', 'type': 'Album',
        'artists': [{'name': 'Artist & Friends'}], 'year': '1998', 'thumbnails': [],
        'tracks': [{'videoId': 'live-version', 'title': 'Owned Song (Live)', 'duration': '4:00',
                    'artists': [{'name': 'Artist & Friends'}]}]})
    song_app['clients'][song_app['main_id']] = remote
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(f'{song_app["base"]}/playlist/{song_app["source"]}')
    page.locator('tr.srow[data-vid="owned-song"] .ptitle').click()
    table = page.get_by_role('table', name='Albums', exact=True)
    expect(table.locator('tbody tr')).to_have_count(4)
    expect(page.get_by_role('table', name='Versions').locator('tbody tr')).to_have_count(4)
    live = table.locator('tbody tr').filter(has=page.get_by_role('link', name='Live release', exact=True))
    expect(live.locator('td')).to_have_text(['', 'Live release', '1998', '1', '', '', 'Save'])
    expect(live.get_by_role('link', name='Live release', exact=True)).to_have_attribute('href', '/album?browse=MPRE_live')
    expect(live.locator('.album-art-slot img')).to_have_attribute('src', '/static/nag/intro.webp')
    expect(table.get_by_role('link', name='Unrelated release', exact=True)).to_have_count(0)
    for width in (1024, 1440, 1920):
        page.set_viewport_size({'width': width, 'height': 1000})
        page.evaluate('document.fonts.ready')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path=Path(request.config.getoption('output')) / f'all-version-albums-{width}.png', full_page=True)
    live.get_by_role('button', name='Save', exact=True).click()
    expect(live.get_by_role('button', name='Unsave', exact=True)).to_be_enabled()
    assert 'MPRE_live' in song_app['store'].collection.saved_album_ids()
    page.reload()
    expect(live.get_by_role('button', name='Unsave', exact=True)).to_be_enabled()
    live.get_by_role('button', name='Unsave', exact=True).click()
    expect(live.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    assert 'MPRE_live' not in song_app['store'].collection.saved_album_ids()
    assert 'MPRE_track' in song_app['store'].collection.saved_album_ids()
    assert remote.rated == [('PL_LIVE', 'LIKE'), ('PL_LIVE', 'INDIFFERENT')]


def test_local_album_without_art_can_be_saved_and_unsaved_offline(song_app, page, tmp_path, request):
    from yt_playlist.library.local_music import file_revision

    audio = tmp_path / 'song.flac'
    audio.write_bytes(b'controlled audio')
    music = song_app['app'].state.local_music
    with music.lock:
        music._publish({'folders': {str(tmp_path): {'available': True, 'indexed': 1}},
                        'files': {'offline-song': {
                            'title': 'Offline song', 'artist': 'Local artist', 'album': 'Local album',
                            'duration': 180, 'tagged': True, 'root': str(tmp_path), 'file': audio.name,
                            'revision': file_revision(audio.stat())}}})
    song_app['clients'].clear()
    local, = song_app['store'].tracks.local_sources.local_playback_sources()
    recording = local['recording_id']
    album, = song_app['store'].tracks.recording_albums([recording])
    assert album['album'] == 'Local album' and not album['thumb']
    page.goto(f'{song_app["base"]}/track/recording/{recording}')
    albums = page.get_by_role('table', name='Albums', exact=True)
    placeholder = albums.locator('.album-thumb .entity-thumbnail-placeholder')
    expect(placeholder).to_be_visible()
    expect(albums.locator('.album-art-slot img')).to_have_count(0)
    title = albums.get_by_role('link', name='Local album', exact=True)
    expect(title).to_be_visible()
    expect(title).to_have_attribute('href', '/album?browse=' + album['browse'])
    assert albums.locator('.album-art-slot').bounding_box()['height'] == 48
    library_states = page.locator('[data-album-library]').evaluate_all('''nodes => nodes.map(node => {
        const state = Alpine.$data(node);
        return {browse: state.browse, saved: state.saved, local: state.local,
                busy: state.busy, pending: state.pending, disabled: state.disabled};
    })''')
    assert all(state['local'] and not state['busy'] and not state['disabled'] for state in library_states), library_states
    albums.get_by_role('button', name='Save', exact=True).click()
    unsave_button = albums.get_by_role('button', name='Unsave', exact=True)
    expect(unsave_button).to_be_visible()
    expect(unsave_button).to_be_enabled()
    song_app['store'].collection.replace_saved_albums([])
    page.reload()
    expect(albums.get_by_role('button', name='Unsave', exact=True)).to_be_visible()
    page.evaluate('''() => Promise.all(document.getAnimations().filter(
        animation => Number.isFinite(animation.effect.getTiming().iterations)
    ).map(animation => animation.finished.catch(() => {})))''')
    page.screenshot(path=Path(request.config.getoption('output')) / 'local-album-saved-offline.png', full_page=True)
    albums.get_by_role('button', name='Unsave', exact=True).click()
    save_button = albums.get_by_role('button', name='Save', exact=True)
    expect(save_button).to_be_visible()
    expect(save_button).to_be_enabled()
    album, = song_app['store'].tracks.recording_albums([recording])
    assert not album['saved']
    assert audio.read_bytes() == b'controlled audio'
    assert song_app['store'].tracks.recording_for_source(local['local_id']) == recording
    page.evaluate('''() => Promise.all(document.getAnimations().filter(
        animation => Number.isFinite(animation.effect.getTiming().iterations)
    ).map(animation => animation.finished.catch(() => {})))''')
    page.screenshot(path=Path(request.config.getoption('output')) / 'local-album-unsaved-offline.png', full_page=True)


@pytest.mark.parametrize('other_available', [False, True], ids=['unavailable', 'both-available'])
def test_versions_highlight_the_playing_youtube_upload(song_app, page, request, other_available):
    store = song_app['store']
    old, playing = '-hw9EPEI860', 'D2rum_ClQM8'
    title = 'And Then the Rain Falls (Album Edit)'
    for video, duration, artist in [(old, 836, 'Blue Amazon'), (playing, 835, 'Blue Amazon, Vicky Webb')]:
        store.tracks.upsert_track(video, title, artist, 'The Javelin', duration,
                                  available=video == playing or other_available, thumbnail='/static/nag/identities.webp')
    recording = store.tracks.recording_for_source(playing)
    store.tracks.associate_youtube_item(old, recording, source='test', evidence={'verified': True},
                                        now=1, same_recording=True)
    status = dict(connected=True, now_playing=dict(video_id=playing, title=title, artist='Blue Amazon'))
    push = mock_playback(page, status)
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(f"{song_app['base']}/track/recording/{recording}")
    versions = page.locator('#track-variants')
    inactive = versions.locator(f'tr[data-vid="{old}"]')
    active = versions.locator('tr.now-playing')
    expect(active).to_have_attribute('data-vid', playing)

    def queue_upload(video, paused=False):
        entry = dict(source='youtube', videoId=video, recordingId=recording, title=title, artist='Blue Amazon')
        page.evaluate('''state => {
            window.playbackController.state = () => state;
            window.dispatchEvent(new CustomEvent('playback-state', {detail: state}));
        }''', dict(entry=entry, paused=paused))
        expect(active).to_have_count(1)
        expect(active).to_have_attribute('data-vid', video)

    queue_upload(playing)
    if other_available:
        expect(inactive).to_have_css('filter', 'none')
        for video, paused in [(playing, True), (playing, False), (old, False)]:
            status['now_playing'].update(video_id=video, paused=paused)
            push()
            page.wait_for_function('''([video, paused]) => {
                const now = window.playbackStatus.snapshot.now_playing;
                return now.video_id === video && now.paused === paused;
            }''', arg=[video, paused])
            # YouTube can switch uploads before the app queue catches up.
            expect(active).to_have_attribute('data-vid', video)
            queue_upload(video, paused)
        versions.screenshot(path=Path(request.config.getoption('output')) / 'playing-upload.png')
        return
    expect(inactive.locator('.track-variant-source-status')).to_have_text(
        'This upload is no longer available on YouTube.')
    expect(inactive).to_have_css('filter', 'grayscale(1)')
    expect(inactive.locator('.entity-thumbnail')).to_be_visible()
    expect(inactive.locator('.song-menu-trigger')).to_be_enabled()
    expect(inactive.locator('.track-variant-variation a')).to_have_attribute(
        'href', f'https://music.youtube.com/watch?v={old}')
    expect(active).to_have_css('filter', 'none')
    expect(active.locator('.track-variant-source-status')).to_have_count(0)
    versions.screenshot(path=Path(request.config.getoption('output')) / 'unavailable-upload.png')
    # An unlisted counterpart can have exactly the old upload's title and artist.
    status['now_playing']['video_id'] = 'another-upload'
    push()
    page.wait_for_function("window.playbackStatus.snapshot.now_playing.video_id === 'another-upload'")
    expect(inactive).not_to_have_class(re.compile(r'\bnow-playing\b'))


def test_native_counterpart_highlights_planned_row_without_fuzzy_version_matching(song_app, page):
    store = song_app['store']
    planned = store.tracks.upsert_track('otg8rxwvfwk', 'El ruso', 'Daymé Arocena', '', 153)
    actual = store.tracks.upsert_track('aekyGjGSsh4', 'El Ruso (Daymé’s Version)', 'Daymé Arocena', '', 151)
    store.playlists.set_playlist_tracks(song_app['source'], [planned, actual])
    status = {'connected': False, 'now_playing': None}
    push = mock_playback(page, status)
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    original = page.locator('tr[data-vid="otg8rxwvfwk"]')
    counterpart = page.locator('tr[data-vid="aekyGjGSsh4"]')

    def playing(video, item=None):
        status.update(connected=True, now_playing={
            'video_id': video, 'title': 'El Ruso (Daymé’s Version)', 'artist': 'Daymé Arocena',
            'playlist_ytm_id': 'SOURCE', 'queue_item': item})
        push()
    playing('aekyGjGSsh4', {'video_id': 'otg8rxwvfwk', 'playlist': 'SOURCE', 'index': 0})
    expect(original).to_have_class('srow now-playing')
    expect(counterpart).not_to_have_class('srow now-playing')
    expect(page.locator('.global-now-playing')).to_contain_text('El Ruso (Daymé’s Version)')
    # The queue position can differ from the local snapshot. The native
    # counterpart identity still identifies the planned YouTube video.
    playing('aekyGjGSsh4', {'video_id': 'otg8rxwvfwk', 'playlist': 'SOURCE', 'index': 1})
    expect(original).to_have_class('srow now-playing')
    expect(counterpart).not_to_have_class('srow now-playing')
    playing('aekyGjGSsh4', {'video_id': 'aekyGjGSsh4', 'playlist': 'SOURCE', 'index': 0})
    expect(original).not_to_have_class('srow now-playing')
    expect(counterpart).to_have_class('srow now-playing')
    playing('aekyGjGSsh4', {'video_id': 'otg8rxwvfwk', 'playlist': 'OTHER', 'index': 0})
    expect(original).not_to_have_class('srow now-playing')
    expect(counterpart).to_have_class('srow now-playing')
    playing('unrelated')
    expect(original).not_to_have_class('srow now-playing')
    # A replacement with no local identity match cannot claim an unrelated row
    # from its endpoint position alone. Exact title/artist fallback remains.
    playing('replacement', {'video_id': 'replacement', 'playlist': 'SOURCE', 'index': 0})
    expect(original).not_to_have_class('srow now-playing')
    expect(counterpart).to_have_class('srow now-playing')
    # Sorting changes the DOM order, while each row retains its source position.
    page.get_by_role('button', name='Song', exact=True).click()
    page.get_by_role('button', name='Song', exact=True).click()
    expect(page.locator('#playlist-track-body tr').first).to_have_attribute('data-vid', 'aekyGjGSsh4')
    playing('aekyGjGSsh4', {'video_id': 'otg8rxwvfwk', 'playlist': 'SOURCE', 'index': 0})
    expect(original).to_have_class('srow now-playing')
    expect(counterpart).not_to_have_class('srow now-playing')


def test_native_queue_position_cannot_highlight_a_different_song(song_app, page):
    store = song_app['store']
    before = store.tracks.upsert_track('prophecy', 'Prophecy At 1420 MHz', 'Boards of Canada', 'Inferno', 180)
    current = store.tracks.upsert_track('want2', 'Want 2', 'Eden Aurelius', 'Plateau', 180)
    store.playlists.set_playlist_tracks(song_app['source'], [before, current])
    status = {'connected': False, 'now_playing': None}
    push = mock_playback(page, status)
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    for item in (None, {'video_id': 'want2', 'playlist': 'SOURCE', 'index': 0},
                 {'video_id': 'want2', 'playlist': 'SOURCE', 'index': 1},
                 {'video_id': 'want2', 'playlist': 'SOURCE', 'index': 99}):
        status.update(connected=True, now_playing={
            'video_id': 'want2', 'title': 'Want 2', 'artist': 'Eden Aurelius',
            'playlist_ytm_id': 'SOURCE', 'queue_item': item})
        push()
        expect(page.locator('.global-now-playing')).to_contain_text('Want 2')
        expect(page.locator('tr.now-playing')).to_have_count(1)
        expect(page.locator('tr.now-playing')).to_have_attribute('data-vid', 'want2')
    status['now_playing'].update(video_id='unknown', title='Unknown song', artist='Unknown artist',
                                queue_item={'video_id': 'unknown', 'playlist': 'SOURCE', 'index': 0})
    push()
    expect(page.locator('tr.now-playing')).to_have_count(0)
    status['now_playing'].update(video_id='want2', title='Want 2', artist='Eden Aurelius',
                                queue_item={'video_id': 'want2', 'playlist': 'SOURCE', 'index': 0})
    push()
    expect(page.locator('tr.now-playing')).to_have_attribute('data-vid', 'want2')


def test_native_position_disambiguates_repeated_videos_after_sorting(song_app, page):
    status = {'connected': False, 'now_playing': None}
    push = mock_playback(page, status)
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    # Local storage deduplicates YouTube videos. Add a repeated rendered entry to
    # exercise the table's handling of native queues that retain repetitions.
    page.locator('tr[data-vid="owned-song"]').evaluate('''row => {
        const repeated = row.cloneNode(true);
        repeated.dataset.playlistIndex = '1';
        row.after(repeated);
    }''')
    rows = page.locator('tr[data-vid="owned-song"]')
    expect(rows).to_have_count(2)
    page.get_by_role('button', name='Song', exact=True).click()
    for video in ('owned-song', 'native-counterpart'):
        status.update(connected=True, now_playing={
            'video_id': video, 'title': 'Different version', 'artist': 'Artist & Friends',
            'playlist_ytm_id': 'SOURCE',
            'queue_item': {'video_id': 'owned-song', 'playlist': 'SOURCE', 'index': 1}})
        push()
        expect(page.locator('tr.now-playing')).to_have_count(1)
        expect(page.locator('tr.now-playing')).to_have_attribute('data-playlist-index', '1')


@pytest.mark.parametrize('width', [1280])
def test_track_details_actions_and_navigation(song_app, page, width, tmp_path):
    song_app['store'].tracks.upsert_track('owned-song', 'Owned Song', 'Artist & Friends', 'Album', 180,
                                          thumbnail='/static/nag/identities.webp')
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    page.get_by_role('link', name='Owned Song', exact=True).click()
    expect(page.get_by_role('heading', name='Owned Song', exact=True)).to_be_visible()
    expect(page.get_by_role('link', name='Source mix', exact=True)).to_be_visible()
    page.wait_for_function("document.querySelector('.track-detail-art').naturalWidth > 0")
    art = page.locator('.track-detail-art').bounding_box()
    hero = page.locator('.library-hero.release-hero').bounding_box()
    assert art['width'] >= hero['width'] and art['height'] >= hero['height']
    ledger = page.locator('[aria-labelledby="track-ledger-title"]')
    expect(ledger.get_by_role('heading', name='Listening history')).to_be_visible()
    like = page.get_by_role('button', name='Like', exact=True)
    dislike = page.get_by_role('button', name='Dislike', exact=True)
    expect(like).to_have_text('')
    expect(dislike).to_have_text('')
    expect(page.locator('.track-detail-actions .track-play')).to_have_text('')
    like.click()
    expect(like).to_have_attribute('aria-pressed', 'true')
    eventually(lambda: song_app['main'].rated[-1:] == [('owned-song', 'LIKE')])
    dislike.click()
    expect(dislike).to_have_attribute('aria-pressed', 'true')
    expect(like).to_have_attribute('aria-pressed', 'false')
    eventually(lambda: song_app['main'].rated[-2:] == [('owned-song', 'LIKE'), ('owned-song', 'DISLIKE')])
    expect(page.get_by_role('button', name='Create playlist with song', exact=True)).to_have_count(0)
    page.locator('.track-release-hero').get_by_role('button', name='More actions for Owned Song', exact=True).click()
    page.get_by_role('menuitem', name='Create playlist from song', exact=True).click()
    dialog = page.get_by_role('dialog', name='Create playlist', exact=True)
    expect(dialog.get_by_label('Playlist name')).to_be_focused()
    dialog.get_by_label('Playlist name').fill('Track favorites')
    dialog.get_by_role('button', name='Create playlist', exact=True).click()
    expect(dialog.get_by_text('Playlist created.', exact=True)).to_be_visible()
    dialog.get_by_role('button', name='Done', exact=True).click()
    expect(page.get_by_role('link', name='Track favorites', exact=True)).to_be_visible()
    page.get_by_role('button', name='Edit metadata', exact=True).click()
    edit = page.get_by_role('dialog', name='Edit Metadata', exact=True)
    edit.get_by_label('Title', exact=True).fill('Corrected song')
    edit.get_by_role('button', name='Save changes', exact=True).click()
    expect(page.get_by_role('heading', name='Corrected song', exact=True)).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=tmp_path / f'track-{width}.png', full_page=True, animations='disabled')
    assert not errors


@pytest.mark.parametrize('width', [1440])
def test_track_library_tables_align_artwork_and_show_album_details(song_app, page, request, width):
    from tests.track_album_support import seed_track_album
    from tests.test_collection_web import AlbumClient

    store = song_app['store']
    store.tracks.upsert_track('owned-song', 'Owned Song', 'Artist & Friends', 'Album', 180,
                             thumbnail='/static/nag/identities.webp')
    seed_track_album(song_app)
    store.tracks.update_recording_metadata(store.tracks.recording_for_source('owned-song'), {
        'title': 'Paris 1985', 'artist': 'Lecomte de Brégeot, Elle Valenci',
        'genre': 'Electronic', 'year': '2019',
    })
    album_client = AlbumClient()
    song_app['clients'][song_app['main_id']] = album_client
    song_app['store'].playlists.ensure_playlist_thumbnail(song_app['source'])
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(f'{song_app["base"]}/playlist/{song_app["source"]}')
    page.locator('tr.srow[data-vid="owned-song"] .ptitle').click()
    expect(page.get_by_role('heading', name='Paris 1985', exact=True)).to_be_visible()
    playlists = page.get_by_role('table', name='Playlists containing this song')
    albums = page.get_by_role('table', name='Albums', exact=True)
    expect(page.get_by_role('heading', name='Playlists', exact=True)).to_be_visible()
    expect(page.get_by_role('heading', name='Albums', exact=True)).to_be_visible()
    expect(page.get_by_role('heading', name='Versions', exact=True)).to_be_visible()
    expect(page.get_by_role('heading', name='Variants', exact=True)).to_have_count(0)
    expect(playlists.locator('input[type=checkbox], .selcell')).to_have_count(0)
    expect(page.locator('.track-library-context [data-song-action]')).to_have_count(0)
    expect(albums.get_by_role('columnheader', name='Year', exact=True).locator('.sort-indicator')).to_have_count(0)
    expect(albums.get_by_role('button', name='Year', exact=True)).to_have_count(0)
    expect(albums.locator('tbody tr').first.locator('td')).to_have_text(['', 'Album', '2023', '2', '2', '3', 'Unsave'])
    playlist_art = playlists.locator('tbody .pl-cover').first.bounding_box()
    album_art = albums.locator('.album-thumb').first.bounding_box()
    variants = page.get_by_role('table', name='Versions')
    variant_art = variants.locator('tbody .pl-cover').first.bounding_box()
    heart = variants.locator('tbody .liked-col').first.bounding_box()
    assert variant_art['x'] + variant_art['width'] <= heart['x']
    assert abs(playlist_art['x'] - variant_art['x']) < 1
    assert variant_art['width'] == pytest.approx(playlist_art['width'])
    assert variant_art['height'] == pytest.approx(playlist_art['height'])
    assert abs(playlist_art['x'] - album_art['x']) < 1
    assert playlist_art['width'] == album_art['width']
    row = variants.locator('tbody tr').first
    artist = row.locator('[data-artist-credit]')
    expect(artist).to_have_text('Lecomte de Brégeot, Elle Valenci')
    assert artist.bounding_box()['height'] > float(artist.evaluate('el => parseFloat(getComputedStyle(el).lineHeight)'))
    centers = row.locator('.entity-thumbnail, .like-btn, .ptitle, [data-artist-credit], .track-variant-variation > a, .ydisplay, .gtag, .num.mono > .track-cell, .rowmenu .song-menu-trigger').evaluate_all('''nodes => nodes.map(node => {
        const rect = node.getBoundingClientRect(); return rect.y + rect.height / 2;
    })''')
    assert max(centers) - min(centers) < 2, centers
    expect(row.locator('.entity-thumbnail > img')).to_be_visible()
    assert row.locator('.entity-thumbnail > img').evaluate('el => el.complete && el.naturalWidth > 0')
    for section in page.locator('.track-detail-section').all():
        expect(section).to_have_css('border-top-width', '0px')
    for card in page.locator('.track-detail .library-table-card').all():
        expect(card).to_have_css('border-top-width', '0px')
        expect(card).to_have_css('border-bottom-width', '0px')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.evaluate('''() => Promise.all(document.getAnimations().filter(
        animation => Number.isFinite(animation.effect.getTiming().iterations)
    ).map(animation => animation.finished.catch(() => {})))''')
    page.evaluate('scrollTo({top: 0, left: 0, behavior: "instant"})')
    page.screenshot(path=Path(request.config.getoption('output')) / f'track-library-tables-{width}.png', full_page=True)
    albums.get_by_role('button', name='Unsave', exact=True).click()
    save_button = albums.get_by_role('button', name='Save', exact=True)
    expect(save_button).to_be_visible()
    expect(save_button).to_be_enabled()
    assert album_client.rated == [('PLAUDIO', 'INDIFFERENT')]
    assert 'MPRE_track' not in song_app['store'].collection.saved_album_ids()
    second = store.tracks.track_ids_for_videos(['album-second'])['album-second']
    for playlist in (song_app['source'], song_app['destination']):
        store.playlists.set_playlist_tracks(playlist, [second])
    page.reload()
    expect(page.get_by_role('heading', name='Playlists', exact=True)).to_have_count(0)
    expect(page.locator('[aria-labelledby="track-playlists-title"]')).to_have_count(0)
    expect(playlists).to_have_count(0)
    expect(albums).to_be_visible()
    page.evaluate('''() => Promise.all(document.getAnimations().filter(
        animation => Number.isFinite(animation.effect.getTiming().iterations)
    ).map(animation => animation.finished.catch(() => {})))''')
    page.evaluate('scrollTo({top: 0, left: 0, behavior: "instant"})')
    page.screenshot(path=Path(request.config.getoption('output')) / f'track-empty-playlists-{width}.png', full_page=True)


@pytest.mark.parametrize('width', [1440])
def test_listening_history_chart_uses_browser_timezone_and_observed_dates(song_app, browser, request, width):
    from datetime import datetime, timezone

    store = song_app['store']
    track = store.tracks.track_detail('owned-song')
    played = datetime(2026, 10, 24, 1, tzinfo=timezone.utc).timestamp()
    observed = played + 86400
    store.history.record_play_event(song_app['main_id'], track['identity_key'], 'owned-song', played,
                                    source_timezone='UTC')
    with store.conn:
        store.conn.execute('INSERT INTO listening_observations(account_id,raw_identity_key,recording_id,'
            'source_day,day,source,precision,first_observed_at,last_observed_at,capture_id,capture_item_id) '
            "VALUES (?,?,?,'2026-10-25','2026-10-25','unknown','legacy_unknown',?,?,?,?)",
            (song_app['main_id'], track['identity_key'], track['recording_id'], observed, observed, 1, 1))
    store.history.record_play_event(song_app['main_id'], track['identity_key'], 'owned-song', played + 3600,
                                    source_timezone='UTC')
    zones = [
        ('America/Costa_Rica', ['Oct 23, 2026', 'Oct 24, 2026'], ['07:00 PM', '07:00 PM']),
        ('Europe/Berlin', ['Oct 24, 2026', 'Oct 25, 2026'], ['03:00 AM', '02:00 AM']),
    ]
    for zone, dates, clocks in zones:
        context = browser.new_context(timezone_id=zone, locale='en-US', viewport={'width': width, 'height': 900})
        page = None
        try:
            page = context.new_page()
            page.clock.install()
            page.goto(song_app['base'] + '/track/owned-song')
            history = page.get_by_role('group', name='Listening history by date', exact=True)
            days = history.locator('.track-history-day')
            expect(days).to_have_count(2)
            for index, (date, clock) in enumerate(zip(dates, clocks)):
                expect(days.nth(index)).to_have_attribute('aria-label', re.compile(re.escape(date) + '.+' + re.escape(clock)))
                expect(days.nth(index)).to_have_attribute('data-count', '2' if index == 0 else '1')
            expect(history.locator('.track-history-axis')).to_contain_text(['0', '1', '2', *dates])
            expect(page.locator('#track-history')).not_to_contain_text('unknown')
            expect(page.locator('#track-history')).not_to_contain_text('UTC')
            expect(page.locator('#track-history')).not_to_contain_text('History observation')
            history.scroll_into_view_if_needed()
            days.first.focus()
            expect(page.get_by_role('tooltip')).to_contain_text(dates[0])
            expect(page.get_by_role('tooltip')).to_have_css('opacity', '1')
            page.screenshot(path=Path(request.config.getoption('output')) / f'track-history-{zone.replace("/", "-")}-{width}.png', full_page=True)
            # The regularly refreshed fragment must initialize its local formatting too.
            days.first.blur()
            with page.expect_response(lambda response: '/history' in response.url):
                page.clock.fast_forward(10100)
            expect(days.first).to_have_attribute('data-count', '2')
            expect(days.first).to_have_attribute('aria-label', re.compile(re.escape(dates[0])))
        finally:
            if page is not None:
                try:
                    page.clock.resume()
                except Exception:
                    pass
            context.close()


@pytest.mark.parametrize('width', [1440])
def test_listening_history_chart_keeps_keyboard_inspection_during_background_work(song_app, page, width):
    from datetime import datetime, timezone

    store = song_app['store']
    track = store.tracks.track_detail('owned-song')
    played = datetime(2026, 10, 24, 12, tzinfo=timezone.utc).timestamp()
    for offset in (0, 86400):
        store.history.record_play_event(song_app['main_id'], track['identity_key'], 'owned-song', played + offset)
    page.set_viewport_size({'width': width, 'height': 900})
    page.clock.install()
    page.goto(song_app['base'] + '/track/owned-song')
    history = page.get_by_role('group', name='Listening history by date', exact=True)
    days = history.locator('.track-history-day')
    expect(days).to_have_count(2)
    history.scroll_into_view_if_needed()
    days.first.focus()
    page.clock.run_for(300)
    tooltip = page.get_by_role('tooltip')
    expect(tooltip).to_have_text(days.first.get_attribute('aria-label'))

    # Scrolling after focus must reposition the readout, not dismiss it.
    page.evaluate('window.scrollBy(0, -32)')
    page.clock.run_for(400)
    expect(days.first).to_be_focused()
    expect(tooltip).to_have_css('opacity', '1')

    # A real HTMX request outside the history must not dismiss its readout.
    page.evaluate("""async () => {
        await htmx.ajax('GET', '/setup', {
            target: '.global-now-playing-slot', swap: 'none'
        });
    }""")
    page.clock.run_for(400)
    expect(days.first).to_be_focused()
    expect(tooltip).to_have_css('opacity', '1')

    # While the listener is inspecting a day, polling must not remove its focus.
    store.history.record_play_event(song_app['main_id'], track['identity_key'], 'owned-song', played + 3600)
    page.clock.fast_forward(10100)
    expect(days.first).to_be_focused()
    expect(tooltip).to_have_css('opacity', '1')
    page.keyboard.press('Tab')
    expect(days.last).to_be_focused()
    expect(tooltip).to_have_text(days.last.get_attribute('aria-label'))
    days.last.blur()
    with page.expect_response(lambda response: '/history' in response.url):
        page.clock.fast_forward(10100)
    expect(days.first).to_have_attribute('data-count', '2')
    expect(tooltip).to_have_css('opacity', '0')
    days.first.focus()
    expect(tooltip).to_have_text(days.first.get_attribute('aria-label'))
    expect(tooltip).to_have_css('opacity', '1')

    # A response already in flight when focus arrives must not remove that focus either.
    pending = []
    page.route('**/history', lambda route: pending.append(route))
    days.first.blur()
    with page.expect_request(lambda request: '/history' in request.url):
        page.clock.fast_forward(10100)
    page.clock.run_for(50)
    assert len(pending) == 1
    days.first.focus()
    with page.expect_response(lambda response: '/history' in response.url):
        pending.pop().continue_()
    page.clock.run_for(400)
    expect(days.first).to_be_focused()
    expect(tooltip).to_have_css('opacity', '1')
    page.unroute('**/history')


def test_listening_history_chart_has_one_day_and_then_more_than_fifty_listens(song_app, page):
    from datetime import datetime, timezone

    store = song_app['store']
    track = store.tracks.track_detail('owned-song')
    started = datetime(2026, 1, 1, 12, tzinfo=timezone.utc).timestamp()
    store.history.record_play_event(song_app['main_id'], track['identity_key'], 'owned-song', started)
    page.clock.install()
    page.goto(song_app['base'] + '/track/owned-song')
    history = page.get_by_role('group', name='Listening history by date')
    expect(history.locator('.track-history-day')).to_have_count(1)
    expect(history.locator('.track-history-day')).to_have_attribute('data-count', '1')
    for n in range(1, 61):
        # Leave an empty calendar day between listens, without plotting false listens.
        store.history.record_play_event(song_app['main_id'], track['identity_key'], 'owned-song',
                                        started + n * 2 * 86400)
    with page.expect_response(lambda response: '/history' in response.url):
        page.clock.fast_forward(10100)
    days = history.locator('.track-history-day')
    expect(days).to_have_count(61)
    assert days.evaluate_all('(nodes) => nodes.reduce((n, el) => n + Number(el.dataset.count), 0)') == 61
    positions = days.locator('.track-history-point').evaluate_all(
        '(nodes) => nodes.map(node => Number(node.getAttribute("cx")))')
    assert positions == sorted(positions) and positions[-1] - positions[0] > 850
    expect(page.locator('#track-history')).not_to_contain_text('Older entries')


@pytest.mark.parametrize('width', [1440])
def test_listening_history_chart_selects_nearest_day_across_sparse_years(song_app, page, request, width):
    from datetime import datetime, timezone

    store = song_app['store']
    track = store.tracks.track_detail('owned-song')
    started = datetime(2024, 1, 1, 12, tzinfo=timezone.utc).timestamp()
    for index, offset in enumerate((0, 365, 730, 730)):
        store.history.record_play_event(song_app['main_id'], track['identity_key'], 'owned-song',
                                        started + offset * 86400 + index * 3600)
    page.clock.install()
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(song_app['base'] + '/track/owned-song')
    history = page.get_by_role('group', name='Listening history by date', exact=True)
    days = history.locator('.track-history-day')
    expect(days).to_have_count(3)
    expect(days.last).to_have_attribute('data-count', '2')
    history.scroll_into_view_if_needed()
    bounds = history.bounding_box()
    # All positions lie in blank space, far from the recorded days. Both
    # directions around a midpoint must select the closest date, at any height.
    for fraction, index, height in ((.1, 0, .25), (.3, 1, .65), (.7, 1, .25), (.9, 2, .65)):
        page.mouse.move(bounds['x'] + bounds['width'] * (.06 + .88 * fraction),
                        bounds['y'] + bounds['height'] * height)
        selected = days.nth(index)
        expect(page.get_by_role('tooltip')).to_have_text(selected.get_attribute('aria-label'))
        expect(page.get_by_role('tooltip')).to_have_css('opacity', '1')
        assert selected.evaluate('(node) => node.matches(":hover")')
    page.evaluate("window.dispatchEvent(new Event('scroll'))")
    expect(page.get_by_role('tooltip')).to_have_css('opacity', '1')
    page.mouse.move(0, 0)
    expect(page.get_by_role('tooltip')).to_have_css('opacity', '0')
    days.first.focus()
    expect(page.get_by_role('tooltip')).to_have_text(days.first.get_attribute('aria-label'))
    page.keyboard.press('Tab')
    expect(days.nth(1)).to_be_focused()
    expect(page.get_by_role('tooltip')).to_have_text(days.nth(1).get_attribute('aria-label'))
    page.screenshot(
        path=Path(request.config.getoption('output')) / f'track-history-sparse-years-{width}.png',
        clip=page.locator('#track-history').bounding_box())
    days.nth(1).blur()
    with page.expect_response(lambda response: '/history' in response.url):
        page.clock.fast_forward(10100)
    expect(days).to_have_count(3)
    history.hover(position={'x': bounds['width'] * .85, 'y': bounds['height'] * .6})
    expect(page.get_by_role('tooltip')).to_have_text(days.last.get_attribute('aria-label'))


@pytest.mark.parametrize('width', [1440])
def test_track_info_shows_existing_cover_without_relationship_editor(song_app, page, request, width):
    store = song_app['store']
    store.tracks.upsert_track('cover-video', 'Cover version', 'Cover artist', '', 180)
    store.tracks.edit_recording_relationships('owned-song', 'link', now=20,
                                               kind='cover_of', other_video='cover-video')
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(f"{song_app['base']}/track/owned-song")
    variants = page.get_by_role('region', name='Versions')
    expect(variants.get_by_role('table', name='Versions').locator('tbody tr')).to_have_count(2)
    expect(variants.get_by_role('link', name='Cover version')).to_be_visible()
    expect(variants.get_by_text('Cover artist')).to_be_visible()
    expect(variants.locator('.track-variant-variation').get_by_text('Cover / YouTube', exact=True)).to_be_visible()
    expect(variants.locator('form, details')).to_have_count(0)
    assert page.request.post(f"{song_app['base']}/track/owned-song/relationships", form={'action': 'unlink'}).status == 404
    page.screenshot(path=Path(request.config.getoption('output')) / f'track-cover-variants-{width}.png', full_page=True)
