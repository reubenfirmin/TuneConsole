"""Mix Tape launches preserve their whole order in the ordinary playlist UI."""

import asyncio
from contextlib import contextmanager
import json
import re
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, expect

from tests.conftest import FakeClient, _track
from tests.sync_support import sync_identity


def _generation_provider():
    return FakeClient(playlists=[{'playlistId': 'SOURCE', 'title': 'Ready', 'count': 3}],
                      tracks={'SOURCE': [_track('one', 'First song', 'Artist'),
                                         _track('two', 'Second song', 'Artist'),
                                         _track('three', 'Third song', 'Artist')]})


@pytest.fixture(scope='session')
def generated_board_template(_pristine_current_schema):
    from tests.home_fixture_support import returning_listener
    from tests.prepared_fixture_support import prepared_template
    from tests.recommendation_support import publish_bundles
    from tests.test_home_other_genres import seed_genres
    from tests.test_mode_cards_route import prepare_home

    def build(source):
        account = source.accounts.upsert_account('main', None, True)
        source.playlists.upsert_playlist(account, 'PLZ', 'Old Mix', 3, 'h', 0.0)
        sync_identity(source, account, _generation_provider(), now=1)
        source.settings.set_setting('onboard_listening_format', 'mixes')
        bundles = seed_genres(source, publish=False)
        long_titles = []
        for track in bundles['all']['wheelhouse']:
            if track['title'].rsplit(' ', 1)[1] in ('5', '8'):
                track['title'] += ' (Extended club remix) (feat. A guest on the original recording)'
                long_titles.append((track['title'], track['key']))
        with source.conn:
            source.conn.executemany('UPDATE recordings SET title=? WHERE identity_key=?', long_titles)
            source.conn.executemany('UPDATE track_sources SET title=? WHERE video_id=?', long_titles)
            from yt_playlist.repos import source_metadata
            source_metadata.refresh_range(source.conn)
        publish_bundles(source, bundles, 1)
        for key, value in (('last_sync_at', '1'), ('onboard_dismissed', '1'), ('home_format', 'mixes')):
            source.settings.set_setting(key, value)
        prepare_home(source, 1)
        returning_listener(source, 'mixes')
        catalog = {'v': _track('v', 'Prepared song', 'Artist')}
        videos = [track['video_id'] for tracks in bundles['all'].values() for track in tracks]
        videos.extend(('one', 'two', 'three'))
        for video, track in source.rec_eligibility.offered_tracks(videos).items():
            catalog[video] = _track(video, track['title'], track['artist'],
                                    track['duration'] or 200, set_video_id='set-' + video)
        wheelhouse = [
            {'key': track['key'], 'video_id': track['video_id'],
             'recording_id': source.tracks.recording_for_source(track['video_id'])}
            for track in bundles['all']['wheelhouse']
        ]
        return catalog, wheelhouse

    with prepared_template(_pristine_current_schema, build) as template:
        yield template


@pytest.fixture
def generated_board_app(store, generated_board_template):
    import socket
    import uvicorn
    from tests.live_server import LiveServer
    from yt_playlist.web.app import create_app

    catalog, wheelhouse = generated_board_template.restore(store)
    provider = _generation_provider()
    provider._catalog.update(catalog)
    account = store.accounts.get_master_account().id
    app = create_app(store, lambda: {account: provider}, now_fn=lambda: 1.0)
    app.state.ctx._test_wheelhouse = wheelhouse
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
        with LiveServer(server, sockets=[sock]):
            yield f'http://127.0.0.1:{port}', app.state.ctx, provider


@contextmanager
def _generation_session(monkeypatch, generated_board_app, page, *, open_home=True):
    base, ctx, provider = generated_board_app
    bridge, frames = ctx.bridge, []
    bridge.queue_frames = []

    async def navigate(frame):
        if frame['type'] == 'playpause':
            await control(frame, timeout=3)
            return
        if frame['type'] in ('refresh-view', 'ensure-playlist-items', 'rate-song'):
            # One-way extension commands: Chrome executes them independently.
            return
        if frame['type'] == 'radio-session':
            bridge.queue_frames.append(frame)
            if (bridge.now_playing and bridge.now_playing.get('video_id') in frame['videoIds']
                    and bridge.now_playing.get('playback_id') == (frame.get('seedPlayback') or {}).get('playbackId')):
                bridge.observe_player({**bridge.now_playing, 'playlist_ytm_id': frame['playlist']},
                                      seen_at=time.monotonic())
            return True
        frames.append(frame)
        query = parse_qs(urlsplit(frame['url']).query)
        playlist = query.get('list', [None])[0]
        video = query['v'][0]
        track = provider._catalog.get(video) or {}
        title = track.get('title') or video
        artist = ', '.join(a['name'] for a in (track.get('artists') or ()) if a.get('name')) or 'Artist'
        bridge.observe_player({'video_id': video, 'playback_id': frame.get('playbackId'),
                              'title': title, 'artist': artist,
                              'playlist_ytm_id': playlist,
                              'brand_known': True, 'brand_id': '',
                              'paused': False, 'output_ready': True, 'muted': False, 'tab_muted': False})
        return True

    async def control(frame, *, timeout):
        assert frame['type'] in ('pause-for-tv', 'playpause')
        paused = frame.get('action') != 'play'
        if bridge.now_playing:
            bridge.observe_player({**bridge.now_playing, 'paused': paused}, seen_at=time.monotonic())
        return 200, json.dumps({'ok': True, 'paused': paused, 'videoId': frame.get('videoId')})

    # Replace only the companion transport. Real send_control must reserve
    # intents, prepare navigation and register the occurrence token used by
    # ended observations; bypassing it makes queue continuation impossible.
    loop = asyncio.new_event_loop()
    transport = threading.Thread(target=loop.run_forever, name='generated-player-transport')
    transport.start()
    connection = bridge.connect(navigate, loop)
    monkeypatch.setattr(bridge, 'request_control', control)
    page.route('https://i.ytimg.com/**', lambda route: route.abort())
    try:
        if open_home:
            page.goto(base)
        yield base, provider, bridge, frames
    finally:
        bridge.disconnect(connection)
        loop.call_soon_threadsafe(loop.stop)
        transport.join(5)
        assert not transport.is_alive()
        loop.close()


@pytest.fixture
def generation_transport(monkeypatch, generated_board_app, page):
    with _generation_session(monkeypatch, generated_board_app, page, open_home=False) as session:
        yield session


@pytest.fixture
def playing_transport(generation_transport):
    # Music keeps reporting during full page navigations. Use the simulated
    # companion's own loop so reports end when the transport closes.
    _, _, bridge, _ = generation_transport
    loop = bridge._loop

    def report_playing():
        if (bridge.now_playing or {}).get('paused') is False:
            bridge.touch_now_playing()
        loop.call_later(2, report_playing)

    loop.call_soon_threadsafe(report_playing)
    return generation_transport


@pytest.fixture
def generation_app(monkeypatch, generated_board_app, page):
    with _generation_session(monkeypatch, generated_board_app, page, open_home=True) as session:
        yield session


def _selected(card):
    return card.locator('[data-tracks]').evaluate('card => JSON.parse(card.dataset.tracks).map(track => track.video_id)')


def _await_playback(page, playlist):
    page.wait_for_function('''playlist => {
      const status = window.playbackController.nativeStatus();
      return status?.now_playing?.playlist_ytm_id === playlist && !status.now_playing.paused;
    }''', arg=playlist, timeout=15000)


def _published_queue(page, store, playlist, provider):
    deadline = time.monotonic() + 15
    state = None
    expected = []
    while time.monotonic() < deadline:
        expected = [row['video_id'] for row in store.charts.playlist_tracks_detail(playlist)]
        state = store.youtube.mirror_state(playlist)
        remote = state['provider_playlist_id'] if state else None
        if remote:
            if state['mirror_baseline'] and not state['mirror_attempt']:
                return remote
            attempt = state['mirror_attempt'] or {}
            if (attempt.get('published_videos') == expected
                    and [track['videoId'] for track in provider._tracks.get(remote, ())] == expected):
                return remote
        page.wait_for_timeout(25)
    remote = state['provider_playlist_id'] if state else None
    pytest.fail(f'The complete saved queue was not published: expected={expected!r} '
                f'remote={remote!r} provider_tracks={[t["videoId"] for t in provider._tracks.get(remote, ())]!r} '
                f'mirror_state={state!r}')


@pytest.mark.parametrize('response_kind', ['redirect'])
def test_generated_response_launches_once_with_a_connected_player(
        generation_app, page, store, response_kind, pytestconfig):
    base, provider, bridge, frames = generation_app
    data = {'name': 'One generated launch', 'tracks': json.dumps([
        {'video_id': 'one', 'title': 'First song', 'artist': 'Artist'},
        {'video_id': 'two', 'title': 'Second song', 'artist': 'Artist'}])}
    if response_kind == 'artist':
        data['artist_start'] = '1'
    if response_kind == 'fragment':
        response = page.request.post(base + '/home/generate', form=data)
        assert response.status == 200
        page.evaluate('''html => {
          const target = document.createElement('div'); document.querySelector('main').append(target);
          htmx.swap(target, html, {swapStyle: 'innerHTML'});
        }''', response.text())
    else:
        page.evaluate('''values => {
          const target = document.createElement('div'); document.querySelector('main').append(target);
          htmx.ajax('POST', '/home/generate', {target, swap: 'innerHTML', values});
        }''', data)
    page.wait_for_function('() => !!document.querySelector("[data-generated-playlist], #playlist-track-body")')
    saved = next(row for row in store.playlists.get_playlists() if row.title == data['name'])
    page.wait_for_function('''playlist => {
      const state = window.playbackController.state();
      return state?.entry.playlistId === playlist && state.entry.videoId === 'one' &&
        !state.starting && !state.failed && !state.paused;
    }''', arg=saved.id, timeout=15000)
    if response_kind == 'artist':
        page.screenshot(path=f"{pytestconfig.getoption('output')}/first-set-confirmed.png", full_page=True)
        page.get_by_role('link', name='Open my first set', exact=True).click()
    page.wait_for_url(f'{base}/playlist/{saved.id}')
    expect(page.locator('#playlist-track-body > tr')).to_have_count(2)
    assert page.locator('#playlist-track-body > tr').evaluate_all(
        "rows => rows.map(row => row.dataset.vid)") == ['one', 'two']
    expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute('data-vid', 'one')
    deadline = time.monotonic() + 15
    while not provider.created and time.monotonic() < deadline:
        page.wait_for_timeout(25)
    assert len(provider.created) == len(frames) == 1
    _await_playback(page, provider.created[0][0])
    assert frames[0]['playbackId'] == bridge.now_playing['playback_id']
    assert parse_qs(urlsplit(frames[0]['url']).query) == {
        'v': ['one'], 'list': [provider.created[0][0]], 'index': ['0']}
    page.screenshot(path=f"{pytestconfig.getoption('output')}/generated-{response_kind}-playlist.png", full_page=True)


def test_mix_card_plays_before_pending_mirror_then_attaches_complete_sequence(
        generation_app, page, store, monkeypatch, pytestconfig):
    from pathlib import Path

    base, provider, bridge, frames = generation_app
    get_playlist = provider.get_playlist
    visible = {'ready': False}

    def delayed_readback(playlist_id, limit=100):
        detail = get_playlist(playlist_id, limit)
        if provider.added and not visible['ready']:
            return {**detail, 'tracks': [], 'trackCount': 0}
        return detail

    monkeypatch.setattr(provider, 'get_playlist', delayed_readback)
    card = page.locator('#gen-wheelhouse')
    chosen = _selected(card)
    card.locator('.gen-poster').focus()
    with page.expect_response(lambda response: response.url.endswith('/home/generate')) as request:
        card.locator('.gen-play').click()
    assert not request.value.json().get('pending')
    assert len(frames) == 1
    assert bridge.now_playing['video_id'] == chosen[0] and not bridge.now_playing['paused']
    expect(card.get_by_role('link', name='Open saved mix')).to_have_count(0)
    expect(card.get_by_text('songs saved', exact=False)).to_have_count(0)
    saved = next(row for row in store.playlists.get_playlists()
                 if row.title.startswith('More in your wheelhouse'))
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(saved.id)] == chosen
    page.wait_for_url(f'{base}/playlist/{saved.id}', timeout=15000)
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'mix-playing-before-youtube-readback.png')
    visible['ready'] = True
    deadline = time.monotonic() + 15
    while not provider.created and time.monotonic() < deadline:
        page.wait_for_timeout(25)
    _await_playback(page, provider.created[0][0])
    assert len(provider.created) == len(provider.added) == len(frames) == 1
    assert provider.added[0][1] == chosen[1:]
    assert [row['videoId'] for row in provider._tracks[provider.created[0][0]]] == chosen
    assert parse_qs(urlsplit(frames[0]['url']).query) == {
        'v': [chosen[0]], 'list': [provider.created[0][0]], 'index': ['0']}
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'mix-recovered-native-playlist.png',
                    full_page=True)


def test_saved_mix_header_plays_while_repairing_an_interrupted_queue(
        generation_transport, page, store, pytestconfig):
    width, height = 1280, 800
    from pathlib import Path
    from tests.test_playlist_mirroring import _video, settle_mirror

    base, provider, _, frames = generation_transport
    account = store.accounts.get_master_account().id
    playlist = store.playlists.create_device_playlist('Chosen Mix Tape',
        [_video(store, video) for video in ('one', 'two', 'three')], account_id=account, generated=True)
    assert settle_mirror(store.youtube, playlist, {account: provider}) == 'confirmed'
    state = store.youtube.mirror_state(playlist)
    remote = state['provider_playlist_id']
    # Reproduce the saved initial interrupted_update, with only one song saved
    # remotely. Header Play must dispatch without waiting for its repair.
    baseline = state['mirror_baseline']
    baseline['items'] = []
    assert store.youtube.repository.confirm_mirror(playlist, baseline)
    assert store.youtube.repository.set_mirror_attempt(playlist, state['local_revision'],
        {'kind': 'conflict', 'reason': 'interrupted_update', 'observed_at': 1})
    provider._tracks[remote] = provider._tracks[remote][:1]
    saved = store.playlists.device_playlist(playlist)

    page.set_viewport_size({'width': width, 'height': height})
    page.goto(f'{base}/playlist/{playlist}')
    expect(page.get_by_role('button', name='Keep this order')).to_have_count(0)
    expect(page.get_by_role('button', name='Use YouTube changes')).to_have_count(0)
    page.locator('.pl-actions > .playlist-play').click()
    page.wait_for_function('''() => {
      const state = window.playbackController.state();
      return state?.entry.videoId === 'one' && !state.starting && !state.paused;
    }''', timeout=15000)

    assert len(frames) == 1
    assert parse_qs(urlsplit(frames[0]['url']).query) == {'v': ['one'], 'list': [remote], 'index': ['0']}
    deadline = time.monotonic() + 15
    while ([row['videoId'] for row in provider._tracks[remote]] != ['one', 'two', 'three']
           and time.monotonic() < deadline):
        page.wait_for_timeout(25)
    assert [row['videoId'] for row in provider._tracks[remote]] == ['one', 'two', 'three']
    # One-way playback ensures membership without running the periodic mirror
    # worker (disabled in this fixture). The next mirror pass confirms and clears
    # the saved conflict without altering the repaired queue.
    assert settle_mirror(store.youtube, playlist, {account: provider}) == 'confirmed'
    assert store.youtube.mirror_state(playlist)['mirror_attempt'] is None
    assert store.playlists.device_playlist(playlist) == saved
    expect(page.locator('#playlist-track-body > tr')).to_have_count(3)
    expect(page.locator('.pl-actions > .playlist-play')).to_have_attribute('aria-label', 'Pause')
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / f'repaired-mix-{width}.png', full_page=True)


def test_empty_retained_selection_cannot_replace_a_live_mix(generation_app, page):
    card = page.locator('#gen-wheelhouse')
    selected = _selected(card)
    page.evaluate('''() => {
      const card = document.querySelector('#gen-wheelhouse');
      const context = {...generationContext(card), tracks: [], title: 'Songs close to what you play most.'};
      generationRememberReturn(context, true);
      sessionStorage.setItem(generationSelectionKey(card.id, []), 'uncertain');
    }''')
    page.reload()
    expect(card.locator('.gen-poster-cell')).to_have_count(4)
    expect(card.locator('.gen-play')).to_be_enabled()
    assert _selected(card)
    assert selected
    assert page.evaluate("generationRetainedReturn(document.querySelector('#gen-wheelhouse'))") is None


@pytest.mark.parametrize('width,height', [(1440, 1000), (1920, 1080)])
def test_mix_card_descriptions_clear_regenerate_after_reload(
        generation_transport, page, store, width, height, output_path):
    from pathlib import Path
    from tests.home_fixture_support import returning_listener
    from tests.visual_support import capture

    base, _, _, _ = generation_transport
    returning_listener(store, 'radio')
    page.set_viewport_size({'width': width, 'height': height})
    page.goto(base + '/#radio')
    page.get_by_role('tab', name='Mix tapes', exact=True).click()
    cards = page.locator('#home-mode-cards > .gen-card')
    expect(cards.locator('.gen-theme')).to_have_count(4)
    page.reload()
    expect(cards.locator('.gen-theme')).to_have_count(4)
    page.evaluate('document.fonts.ready')
    gaps = {}
    for card in cards.all():
        lane = card.get_attribute('id')
        concept = card.locator('.gen-concept')
        refresh = card.get_by_role('button', name='Regenerate this mix')
        before = concept.bounding_box()['width']
        card.hover()
        expect(refresh).to_have_css('opacity', '1')
        capture(card, path=Path(output_path) / f'mix-{width}-{lane}.png')
        assert concept.bounding_box()['width'] == pytest.approx(before, abs=0.05)
        page.mouse.move(0, 0)
        concept.focus()
        page.keyboard.press('Tab')
        expect(refresh).to_be_focused()
        expect(refresh).to_have_css('opacity', '1')
        box = concept.bounding_box()
        assert box['width'] == pytest.approx(before, abs=0.05)
        gaps[lane] = refresh.bounding_box()['x'] - (box['x'] + box['width'])
        assert card.locator('.gen-theme').evaluate('''el => {
            const text = document.createRange();
            text.selectNodeContents(el);
            return text.getClientRects().length <= 2;
        }''')
    assert min(gaps.values()) > 0, gaps


def test_restored_mix_recovers_expired_artwork(generation_app, page, pytestconfig):
    from pathlib import Path

    page.route('**/expired-cover.svg', lambda route: route.fulfill(status=404))
    page.route('https://i.ytimg.com/**', lambda route: route.fulfill(
        content_type='image/svg+xml', body='''<svg xmlns="http://www.w3.org/2000/svg" width="200" height="200">
        <rect width="200" height="200" fill="teal"/><circle cx="100" cy="100" r="60" fill="gold"/></svg>'''))
    expect(page.locator('#gen-wheelhouse [data-tracks]')).to_be_attached()
    page.evaluate('''() => {
      const context = generationContext(document.querySelector('#gen-wheelhouse'));
      context.tracks.forEach(track => { track.thumbnail = location.origin + '/expired-cover.svg'; });
      generationRememberReturn(context, true);
    }''')
    page.reload()
    card = page.locator('#gen-wheelhouse')
    expect(card.locator('.gen-poster-cell img')).to_have_count(4)
    page.wait_for_function('''() => [...document.querySelectorAll('#gen-wheelhouse .gen-poster-cell img')]
      .every(image => image.naturalWidth > 0 && image.currentSrc.includes('i.ytimg.com'))''')
    card.screenshot(path=Path(pytestconfig.getoption('--output')) / 'restored-mix-artwork.png')
    tracks = card.locator('[data-tracks]').evaluate('body => JSON.parse(body.dataset.tracks)')
    card.locator('.gen-theme').click()
    expect(card.locator('.gen-focus')).to_be_visible()
    expect(card.locator('.gen-title')).to_have_text([track['title'] for track in tracks])
    expect(card.locator('.gen-th img')).to_have_count(len(tracks))
    page.wait_for_function('''() => [...document.querySelectorAll('#gen-wheelhouse .gen-th img')]
      .every(image => image.naturalWidth > 0 && image.currentSrc.includes('i.ytimg.com'))''')
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'restored-mix-preview.png', full_page=True)


def test_seed_grid_has_one_play_overlay_and_keeps_title_links(
        generation_transport, page, store, pytestconfig):
    height = 650
    from pathlib import Path
    from tests.home_fixture_support import returning_listener

    base, _, _, _ = generation_transport
    returning_listener(store, 'radio')
    page.set_viewport_size({'width': 1440, 'height': height})
    page.goto(base + '/#radio')
    seeds = page.locator('.radio-seed')
    expect(seeds).to_have_count(16, timeout=20000)
    seeds.first.locator('.radio-seed-start').focus()
    page.mouse.move(0, 0)
    page.wait_for_function('''() => {
      const controls = [...document.querySelectorAll('.radio-seed-launch')];
      return controls.filter(control => +getComputedStyle(control).opacity > .99).length === 1
        && +getComputedStyle(controls[0]).opacity > .99;
    }''')
    seeds.nth(3).hover()
    page.wait_for_function('''() => {
      const controls = [...document.querySelectorAll('.radio-seed-launch')];
      return controls.filter(control => +getComputedStyle(control).opacity > .01).length === 1
        && +getComputedStyle(controls[3]).opacity > .99;
    }''')
    # The title opens the track; the visible play control starts radio. Both
    # must remain reachable in shallow desktop windows without forced clicks.
    title = seeds.nth(3).locator('.radio-seed-info a')
    assert title.get_attribute('href').startswith('/track/recording/')
    title.click(trial=True)
    seeds.nth(3).locator('.radio-seed-play').click(trial=True)
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / f'on-air-grid-{height}.png')


@pytest.mark.parametrize('paused,renamed,reload_session', [
    (True, True, True),
], ids=['paused-renamed-reloaded'])
def test_mix_replaces_on_air_and_returns_to_chooser(
        generation_app, generated_board_app, page, store, pytestconfig, paused, renamed, reload_session):
    _mix_replaces_on_air_and_returns_to_chooser(
        generation_app, generated_board_app, page, store, pytestconfig,
        paused, renamed, reload_session)


def _mix_replaces_on_air_and_returns_to_chooser(
        generation_app, generated_board_app, page, store, pytestconfig, paused, renamed, reload_session):
    from pathlib import Path
    from tests.home_fixture_support import returning_listener

    base, provider, bridge, frames = generation_app
    _, ctx, _ = generated_board_app
    returning_listener(store, 'radio')
    selected = json.loads(page.locator('#gen-wheelhouse [data-tracks]').get_attribute('data-tracks'))
    started = ctx.radio.start(recording_key=selected[0]['key'])
    page.evaluate('entries => window.playbackController.play(entries)', started['entries'])
    page.wait_for_function('window.playbackController.state()?.paused === false')
    if not (paused or renamed or reload_session):
        # The mirror worker may claim On Air's app playlist before a Mix Tape
        # replaces it. Its Radio checkpoint still belongs to the same episode.
        account = store.accounts.get_master_account().id
        assert store.youtube.repository.choose_mirror_account(started['local_id'], account)
    if paused:
        page.evaluate("window.playbackController.command('pause')")
        page.wait_for_function('window.playbackController.state()?.paused === true')
    if renamed:
        with store._lock:
            store.conn.execute('UPDATE recordings SET identity_key=? WHERE id=?',
                               ('corrected title|corrected artist', selected[0]['recording_id']))
            store.conn.commit()
    if reload_session:
        page.goto(base + '/#radio')
    else:
        page.get_by_role('tab', name='On air', exact=True).click()
    expect(page.locator('.radio-session')).to_be_visible(timeout=15000)
    page.get_by_role('tab', name='Mix tapes', exact=True).click()
    page.locator('#gen-wheelhouse .gen-poster').focus()
    with page.expect_response(lambda response: response.url.endswith('/home/generate')) as saved:
        page.locator('#gen-wheelhouse .gen-play').click()
    page.wait_for_url('**' + saved.value.json()['playlist_url'])
    mix_id = int(saved.value.json()['playlist_url'].rsplit('/', 1)[1])
    page.wait_for_function('''playlist => {
      const state = window.playbackController.state();
      return state?.entry.playlistId === playlist && !state.starting && !state.paused;
    }''', arg=mix_id)
    assert not ctx.radio.status()['active']
    # Useful Mix audio precedes independent native publication. The handoff
    # checks below need the completed native source, rather than assuming it
    # was already attached when the saved app playlist opened.
    remote = _published_queue(page, store, mix_id, provider)
    _await_playback(page, remote)
    page.goto(base + '/#radio')
    expect(page.locator('.radio-session')).to_be_hidden()
    expect(page.locator('.radio-seed')).to_have_count(16, timeout=20000)
    assert bridge.now_playing['playlist_ytm_id'] == remote and not bridge.now_playing['paused']
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'on-air-chooser-after-mix.png')
    # Launch through the actual grid after the handoff, not a direct backend
    # start that would bypass the old paused queue and browser launch state.
    with page.expect_response(lambda response: response.url.endswith('/radio/start')) as restarted:
        page.locator('.radio-seed').nth(3).hover()
        page.locator('.radio-seed-play').nth(3).click()
    assert restarted.value.status == 200 and restarted.value.json()['ok']
    page.wait_for_function('''() => {
      const state = window.playbackController.state();
      return state?.entry.radio && !state.starting && !state.paused;
    }''')
    expect(page.locator('.radio-session')).to_be_visible(timeout=15000)
    expect(page.locator('.radio-direction')).to_have_count(4, timeout=15000)
    page.wait_for_function('''() => [...document.querySelectorAll('.radio-direction')]
      .every(stream => stream.querySelector('.radio-proposed-track'))''', timeout=15000)
    assert ctx.radio.status()['active'] and ctx.radio.status()['position'] == 0
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'on-air-starter-confirmed.png',
                    full_page=True)
    if not (paused or renamed or reload_session):
        second_radio = restarted.value.json()
        assert store.youtube.repository.choose_mirror_account(second_radio['local_id'], account)
        # Play from a new tab with no remembered queue. The server still owns
        # the active episode, so the handoff must discover and stop it.
        playlist_url = saved.value.json()['playlist_url']
        browser = page.context.browser
        page.close()
        fresh_context = browser.new_context()
        try:
            fresh = fresh_context.new_page()
            fresh.goto(base + playlist_url)
            assert fresh.evaluate('window.playbackController.state()?.entry?.radio?.episode_id ?? null') is None
            assert ctx.radio.status()['episode_id'] == second_radio['episode_id']
            assert ctx.radio.status()['active']
            with fresh.expect_response(lambda response: response.url.endswith('/radio/stop')) as stopped:
                fresh.locator('.pl-actions > .playlist-play').click()
            assert stopped.value.status == 200 and stopped.value.json()['ok']
            _await_playback(fresh, remote)
            launched = parse_qs(urlsplit(frames[-1]['url']).query)
            assert launched['list'] == [remote]
            assert launched['v'] == [provider._tracks[remote][0]['videoId']]
            assert not ctx.radio.status()['active']
        finally:
            fresh_context.close()


@pytest.mark.parametrize('late_initial_read', [True], ids=['late-rating'])
def test_on_air_row_heart_updates_now_playing_before_the_rating_response(
        playing_transport, generated_board_app, page, store, pytestconfig, late_initial_read):
    from pathlib import Path
    from tests.home_fixture_support import returning_listener

    base, _, _, _ = playing_transport
    _, ctx, _ = generated_board_app
    returning_listener(store, 'radio')
    selected = ctx._test_wheelhouse
    started = ctx.radio.start(recording_key=selected[0]['key'])
    page.goto(base + '/#radio')
    pending = []
    initial_read = []
    rating_url = f'{base}/track/recording/{started["entries"][0]["recordingId"]}/rating'

    def hold_rating(route):
        if route.request.method == 'POST':
            pending.append(route)
        elif late_initial_read:
            initial_read.append(route)
        else:
            route.continue_()

    page.route(rating_url, hold_rating)
    page.evaluate('entries => window.playbackController.play(entries)', started['entries'])
    page.wait_for_function('window.playbackController.state()?.paused === false')
    entry = page.evaluate('window.playbackController.state().entry')
    row = page.locator(f'.radio-session tr.srow[data-recording-id="{entry["recordingId"]}"]')
    heart = row.locator('.like-btn')
    dock = page.locator('.global-now-playing')
    player_heart = dock.get_by_role('button', name='Like', exact=True)
    expect(heart).to_have_attribute('aria-pressed', 'false')
    expect(player_heart).to_have_attribute('aria-pressed', 'false')
    for liked in (True, False):
        with page.expect_request(lambda request: request.url == rating_url and request.method == 'POST'):
            heart.click()
        expect(heart).to_have_attribute('aria-pressed', str(liked).lower())
        expect(player_heart).to_have_attribute('aria-pressed', str(liked).lower())
        assert len(pending) == 1, 'One shared mutation for both hearts'
        with page.expect_response(lambda response: response.url == rating_url and response.request.method == 'POST'):
            pending.pop().continue_()
        page.wait_for_function('Alpine.$data(document.querySelector(".global-now-playing")).ratingTail === null')
        if initial_read:
            assert len(initial_read) == 1
            # A read begun before the click must not undo a newer confirmed choice.
            with page.expect_event('requestfinished', predicate=lambda request:
                                   request.url == rating_url and request.method == 'GET'):
                initial_read.pop().fulfill(json={'recording_id': entry['recordingId'], 'status': 'INDIFFERENT'})
            page.evaluate('() => new Promise(requestAnimationFrame)')
            expect(heart).to_have_attribute('aria-pressed', 'true')
            expect(player_heart).to_have_attribute('aria-pressed', 'true')
        assert page.request.get(rating_url).json()['status'] == ('LIKE' if liked else 'INDIFFERENT')
        if liked:
            page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'on-air-matching-hearts.png')
    with page.expect_request(lambda request: request.url == rating_url and request.method == 'POST'):
        heart.click()
    expect(heart).to_have_attribute('aria-pressed', 'true')
    expect(player_heart).to_have_attribute('aria-pressed', 'true')
    pending.pop().fulfill(json={'ok': False})
    expect(heart).to_have_attribute('aria-pressed', 'true')
    expect(player_heart).to_have_attribute('aria-pressed', 'true')
    assert page.evaluate('window.playbackController.state().entry.recordingId') == entry['recordingId']


@pytest.mark.parametrize('paused', [False], ids=['playing'])
def test_active_on_air_keeps_a_return_link_away_from_the_radio_tab(
        playing_transport, generated_board_app, page, store, pytestconfig, paused):
    from pathlib import Path
    from tests.home_fixture_support import returning_listener
    from yt_playlist.core.music_api_contract import PlayMusic
    from yt_playlist.composition.music_api_composition import music_api

    base, _, _, frames = playing_transport
    _, ctx, _ = generated_board_app
    returning_listener(store, 'radio', 'mixes')
    selected = ctx._test_wheelhouse
    started = ctx.radio.start(recording_key=selected[0]['key'])
    page.goto(base + '/#radio')
    page.evaluate('entries => window.playbackController.play(entries)', started['entries'])
    page.wait_for_function('window.playbackController.state()?.paused === false')
    if paused:
        page.evaluate("window.playbackController.command('pause')")
    playing = page.evaluate('window.playbackController.state().entry.recordingId')
    dispatched = len(frames)
    dock = page.locator('.global-now-playing')
    link = dock.get_by_role('link', name=re.compile(r'^Back to radio:'))
    expect(link).to_have_count(0)
    page.get_by_role('tab', name='Mix tapes', exact=True).click()
    expect(page.get_by_role('tab', name='Mix tapes', exact=True)).to_have_attribute('aria-selected', 'true')
    expect(page.locator('#gen-wheelhouse')).to_be_visible()
    expect(link).to_be_visible()
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / f'on-air-return-{paused}.png')
    link.click()
    expect(page.get_by_role('tab', name='On air', exact=True)).to_have_attribute('aria-selected', 'true')
    expect(page.locator('.radio-session')).to_be_visible()
    expect(link).to_have_count(0)
    assert page.evaluate('window.playbackController.state().entry.recordingId') == playing
    assert len(frames) == dispatched
    page.get_by_role('link', name='Artists', exact=True).click()
    expect(link).to_be_visible()
    page.reload()
    expect(link).to_be_visible()
    # Returning to an already active On Air session renders the panel inline on
    # the first response without firing a deferred fragment request.
    fragments = []
    page.route(base + '/?panel=radio&fragment=1', lambda route: (fragments.append(route.request.url), route.continue_()))
    for direct in (False, True):
        if direct:
            assert ctx.bridge.now_playing and ctx.bridge.now_playing['paused'] is paused
            page.goto(base + '/artists')
            expect(link).to_be_visible()
        expect(link).to_have_attribute('href', '/?panel=radio#radio')
        if direct:
            page.goto(link.evaluate('a => a.href'), wait_until='domcontentloaded')
        else:
            link.click()
        expect(page.locator('#home')).to_have_attribute('data-home-panel', 'radio')
        expect(page.get_by_role('tab', name='On air', exact=True)).to_have_attribute('aria-selected', 'true')
        expect(page.locator('.radio-session')).to_be_visible()
        expect(page.locator('[data-dash="radio"] [data-home-skeleton]')).to_have_count(0)
        expect(link).to_have_count(0)
        assert fragments == []
        assert len(frames) == dispatched
    # Replacing radio with an ordinary track must not keep its return context.
    entries = music_api(ctx).queue(PlayMusic(kind='track', id=selected[-1]['recording_id']))
    page.evaluate('entries => window.playbackController.play(entries)', entries)
    page.wait_for_function('window.playbackController.state()?.paused === false')
    page.get_by_role('tab', name='Mix tapes', exact=True).click()
    expect(link).to_have_count(0)
    page.reload()
    expect(page.locator('#home')).to_have_attribute('data-home-panel', 'directions')
    expect(page.locator('#gen-wheelhouse')).to_be_visible()


@pytest.mark.parametrize('refresh_menu', [True], ids=['renewed-menu'])
def test_on_air_continues_and_can_change_songs_after_first_end(
        generation_transport, generated_board_app, page, store, pytestconfig, refresh_menu):
    from pathlib import Path
    from tests.home_fixture_support import returning_listener

    base, provider, bridge, frames = generation_transport
    _, ctx, _ = generated_board_app
    def wait_for_position(position):
        deadline = time.monotonic() + 15
        while (state := page.request.get(base + '/radio/status').json())['position'] != position:
            assert time.monotonic() < deadline, state
            page.wait_for_timeout(25)
        return state

    def prepared_entries(position):
        deadline = time.monotonic() + 15
        while len(saved := store.playlists.device_playlist(started['local_id'])['entries']) < position + 3:
            assert time.monotonic() < deadline, {'position': position, 'entries': saved}
            page.wait_for_timeout(25)
        return saved

    returning_listener(store, 'radio')
    selected = ctx._test_wheelhouse
    started = ctx.radio.start(recording_key=selected[0]['key'])
    if not refresh_menu:
        page.set_viewport_size({'width': 1600, 'height': 1100})
        page.goto(base + '/')
        on_air = page.get_by_role('tab', name='On air', exact=True)
        expect(on_air).to_be_visible()
        on_air.click()
        expect(on_air).to_have_attribute('aria-selected', 'true')
    else:
        page.goto(base + '/#radio')
    page.evaluate('entries => window.playbackController.play(entries)', started['entries'])
    page.wait_for_function('window.playbackController.state()?.paused === false')
    expect(page.locator('.radio-proposed-track').first).to_be_visible(timeout=15000)
    first = page.evaluate('window.playbackController.state().entry')
    playback_id = frames[-1]['playbackId']
    initial_entries = prepared_entries(0)
    remote = _published_queue(page, store, started['local_id'], provider)
    next_video = store.charts.playlist_tracks_detail(started['local_id'])[1]['video_id']
    next_track = provider._catalog.get(next_video) or {}
    next_artist = ', '.join(a['name'] for a in (next_track.get('artists') or ()) if a.get('name')) or 'Artist'
    # Native YouTube playback advances to the next prepared song in the playlist;
    # the app adopts that occurrence and rotates On Air without dispatching /play.
    bridge.observe_player({
        'video_id': next_video, 'playback_id': playback_id,
        'title': next_track.get('title') or next_video, 'artist': next_artist,
        'playlist_ytm_id': remote, 'brand_known': True, 'brand_id': '',
        'paused': False, 'output_ready': True, 'muted': False, 'tab_muted': False,
    })
    page.wait_for_function('''id => {
      const state = window.playbackController.state();
      return state?.entry.recordingId !== id && !state.starting && !state.paused;
    }''', arg=first['recordingId'], timeout=15000)
    second = page.evaluate('window.playbackController.state().entry')
    wait_for_position(1)
    current_position = ctx.radio.status()['position']
    saved = prepared_entries(current_position)
    song = page.locator(f'.radio-proposed-track:not([data-video-id="{second["videoId"]}"])').first
    target = song.get_attribute('data-video-id')
    target_recording = int(song.get_attribute('data-discovery-recording-id'))
    previous_occurrence = next((row for row in saved[current_position + 1:]
                                if row['recording_id'] == target_recording), None)
    selections = []

    def selection_result(response):
        if response.url.endswith(('/radio/select', '/radio/resume')):
            selections.append(response.json())

    page.on('response', selection_result)
    if refresh_menu:
        def renew_before_selection(route):
            # Reproduce a publication racing the click, with the chosen song
            # still offered. Exercise the real backend and frontend recovery.
            with ctx.radio.operation:
                ctx.radio.session.directions.menu_id = 'renewed-during-selection'
            route.continue_()

        page.route('**/radio/select', renew_before_selection, times=1)
    song.locator('.radio-proposed-art').click()
    # A stale first receipt is not the end of the user's action. Require the
    # originally clicked song to actually start after bounded reconciliation.
    try:
        page.wait_for_function('''key => {
          const state = window.playbackController.state();
          return state?.entry.videoId === key && !state.starting && !state.paused;
        }''', arg=target, timeout=15000)
    except PlaywrightTimeoutError:
        pytest.fail(str({'target': target, 'selections': [
            {key: result.get(key) for key in ('ok', 'stale', 'reason', 'position', 'entries')}
            for result in selections],
                         'playback': page.evaluate('window.playbackController.state()')}))
    assert selections and selections[-1].get('ok') and selections[-1].get('entries'), selections
    assert all(result.get('ok') is False and result.get('stale') for result in selections[:-1]), selections
    if refresh_menu:
        assert len(selections) >= 2 and selections[0].get('stale'), selections
    if previous_occurrence:
        assert page.evaluate('window.playbackController.state().entry.occurrenceId') == previous_occurrence['id']
        selected_position = saved.index(previous_occurrence)
        state = wait_for_position(selected_position)
        after = prepared_entries(selected_position)
        # Playback acknowledgement legitimately appends the next forward song.
        # Every previously saved occurrence, recording and source choice must
        # still be identical and in order; the clicked row is not recreated.
        assert after[:len(saved)] == saved
        assert after[selected_position] == previous_occurrence
        assert len({row['id'] for row in after}) == len(after)
        assert len(after) == max(len(saved), selected_position + 3)
        state = ctx.radio.status()
        assert state['tracks'][state['position']]['recording_id'] == target_recording
        assert state['history'][-1]['recording_id'] == target_recording
        assert [row['recording_id'] for row in after] == [row['recording_id'] for row in state['tracks']]
        report = Path(pytestconfig.getoption('--output'))
        report.mkdir(parents=True, exist_ok=True)
        (report / f'on-air-occurrences-{refresh_menu}.json').write_text(json.dumps({
            'before': saved, 'after': after, 'clicked': previous_occurrence,
            'position': state['position'], 'history': state['history'],
        }, indent=2))
    assert ctx.radio.status()['active']
    if not refresh_menu:
        page.wait_for_function('''() => {
            const home = Alpine.$data(document.querySelector('.radio-home'));
            const entry = window.playbackController.state().entry;
            const dock = Alpine.$data(document.querySelector('.global-now-playing'));
            return !home.pendingSong && home.state.tracks[home.state.position]?.key === entry.recordingKey
                && dock.nowPlaying.video_id === entry.videoId && !dock.nowPlaying.paused;
        }''', timeout=10000)
        expect(page.locator('tr.radio-playing')).to_have_attribute('data-recording-key',
            page.evaluate('window.playbackController.state().entry.recordingKey'))
        page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'on-air-queued-selection-final.png',
                        full_page=True)


@pytest.mark.parametrize('already_playing', [False, True], ids=['idle', 'replace-session'])
def test_playlist_radio_launch_survives_initial_status(
        generation_transport, generated_board_app, page, store, already_playing):
    from tests.home_fixture_support import returning_listener
    from tests.test_playlist_mirroring import _playlist

    base, _, bridge, _ = generation_transport
    _, ctx, _ = generated_board_app
    returning_listener(store, 'radio')
    playlist = _playlist(store, store.accounts.get_master_account().id, 'one', 'two', 'three', 'v')
    page.goto(f'{base}/playlist/{playlist}')
    if already_playing:
        started = ctx.radio.start(recording_key=ctx._test_wheelhouse[0]['key'])
        page.evaluate('entries => window.playbackController.play(entries)', started['entries'])
        page.wait_for_function('window.playbackController.state()?.paused === false')
        assert bridge.now_playing['video_id'] != 'one'

    # Deliver the current session after On Air mounts but before its deferred start.
    page.evaluate('''state => {
      document.addEventListener('radio-session-state', () => queueMicrotask(() => {
        window.dispatchEvent(new CustomEvent('radio-live-update', {detail: state}));
      }), {once: true});
    }''', ctx.radio.status())
    starts = []
    page.on('request', lambda request: starts.append(request.post_data_json)
            if request.url.endswith('/radio/start') else None)
    page.get_by_role('link', name='Start radio from this playlist').click()
    page.wait_for_function('''() => {
      const state = window.playbackController.state();
      return state?.entry.videoId === 'one' && !state.paused && !state.starting;
    }''', timeout=15000)
    assert [request['playlist_id'] for request in starts] == [playlist]
    assert bridge.now_playing['video_id'] == 'one'
    expect(page.locator('.radio-session')).to_be_visible(timeout=15000)


def test_second_tab_shows_poster_without_starting_another_player(
        generation_transport, generated_board_app, page, store):
    from tests.home_fixture_support import returning_listener

    base, _, bridge, _ = generation_transport
    _, ctx, _ = generated_board_app
    returning_listener(store, 'radio')
    started = ctx.radio.start(recording_key=ctx._test_wheelhouse[0]['key'])
    page.goto(base)
    page.wait_for_function('!!window.playbackController')
    page.evaluate('entries => window.playbackController.play(entries)', started['entries'])
    page.wait_for_function('''() => {
      const state = window.playbackController.state();
      return state?.paused === false && !state.starting && !state.restored;
    }''')

    clicked = page.context.new_page()
    errors, sockets = [], []
    clicked.on('pageerror', lambda error: errors.append(str(error)))
    clicked.on('websocket', lambda socket: sockets.append(socket.url))
    try:
        current = bridge.now_playing['video_id']
        clicked.goto(base + '/#radio')
        poster = clicked.get_by_role('button', name='Use the other tab')
        expect(poster).to_be_visible()
        expect(poster).to_be_disabled()
        assert clicked.evaluate('!window.playbackController && !window.Alpine')
        assert clicked.locator('#app-page, .global-now-playing').count() == 0
        clicked.reload()
        expect(poster).to_be_visible()
        assert bridge.now_playing['video_id'] == current and not bridge.now_playing['paused']
        waiting = "async () => (await navigator.locks.query()).pending.some(lock => lock.name === 'tuneconsole-app')"
        clicked.wait_for_function(waiting)
        original_poster = poster.element_handle()
        page.reload()
        page.wait_for_function('!!window.playbackController')
        clicked.wait_for_function(waiting)
        assert original_poster.evaluate('button => button.isConnected')
        expect(poster).to_be_visible()
        assert not errors and not sockets
    finally:
        clicked.close()


def test_stream_song_can_retry_when_playback_lock_is_busy(
        generation_transport, generated_board_app, page, store):
    from tests.home_fixture_support import returning_listener

    base, _, bridge, _ = generation_transport
    _, ctx, _ = generated_board_app
    returning_listener(store, 'radio')
    selected = ctx._test_wheelhouse
    ctx.radio.start(recording_key=selected[0]['key'])
    holder = page.context.new_page()
    try:
        holder.goto(base + '/static/favicon.svg')
        holder.evaluate('''() => {
          void navigator.locks.request('tuneconsole-playback', lock =>
            new Promise(resolve => { window.releaseTestLock = resolve; window.testLockHeld = !!lock; }));
        }''')
        holder.wait_for_function('window.testLockHeld === true')
        page.goto(base + '/#radio')
        song = page.locator('.radio-proposed-track').first
        expect(song).to_be_visible(timeout=15000)
        target = song.get_attribute('data-video-id')
        song.locator('.radio-proposed-art').click()
        page.wait_for_function('''() => Alpine.$data(document.querySelector('.radio-home')).pendingSong?.failed === true''',
                               timeout=15000)
        retry = page.locator(f'.radio-proposed-track[data-video-id="{target}"] .radio-proposed-art').first
        expect(retry).to_be_enabled()
        expect(retry).to_have_attribute('aria-busy', 'false')
        assert retry.get_attribute('aria-label').startswith('Retry playing ')
        holder.evaluate('window.releaseTestLock()')
        retry.click()
        page.wait_for_function('''video => {
          const state = window.playbackController.state();
          return state?.entry.videoId === video && !state.paused && !state.starting;
        }''', arg=target, timeout=15000)
        assert bridge.now_playing['video_id'] == target and bridge.now_playing['paused'] is False
    finally:
        holder.close()


@pytest.mark.parametrize('paused,outcome,boundary', [
    (False, 'rejected', 'source'),
], ids=['playing-rejected-source'])
def test_unaccepted_on_air_launch_preserves_current_song(
        generation_transport, generated_board_app, page, store, stalled_routes, paused, outcome, boundary):
    from tests.home_fixture_support import returning_listener
    from yt_playlist.core.music_api_contract import PlayMusic
    from yt_playlist.composition.music_api_composition import music_api

    base, _, bridge, frames = generation_transport
    _, ctx, _ = generated_board_app
    returning_listener(store, 'radio')
    seed = ctx._test_wheelhouse[0]
    entries = music_api(ctx).queue(PlayMusic(kind='track', id=seed['recording_id']))
    page.goto(base + '/#radio')
    expect(page.locator('.radio-seed')).to_have_count(16, timeout=20000)
    page.evaluate('entries => window.playbackController.play(entries)', entries)
    page.wait_for_function('''() => {
      const state = window.playbackController.state();
      return state && !state.paused && !state.starting;
    }''')
    if paused:
        page.evaluate("window.playbackController.command('pause')")
        page.wait_for_function('window.playbackController.state()?.paused === true')
    original = page.evaluate('window.playbackController.state()')
    dispatches = len(frames)
    requests = []

    def hold_start(route):
        requests.append(route.request.post_data_json)
        stalled_routes.append(route)

    path = '**/radio/seed' if boundary == 'source' else '**/radio/start'
    page.route(path, hold_start)
    with page.expect_request(path):
        page.locator('.radio-seed').nth(3).hover()
        page.locator('.radio-seed-play').nth(3).click()

    if boundary == 'session':
        page.wait_for_function('''() => {
          const state = window.playbackController.state();
          return state && !state.paused && !state.starting;
        }''')
    accepted = page.evaluate('window.playbackController.state()')
    if boundary == 'source':
        assert accepted['entry'] == original['entry']
    else:
        assert accepted['entry']['recordingKey'] == requests[0]['recording_key']
        assert accepted['entry'] != original['entry']
        assert not accepted['paused'] and not accepted['starting']
        assert len(frames) == dispatches + 1
        assert requests[0]['seed_playback_id'] == bridge.now_playing['playback_id']
    token = bridge.now_playing['playback_id']

    def assert_preserved():
        playback = page.evaluate('window.playbackController.state()')
        assert playback and playback['entry'] == accepted['entry']
        assert playback['paused'] == (paused if boundary == 'source' else False)
        assert not playback['starting']
        assert bridge.now_playing['paused'] == playback['paused']
        assert bridge.now_playing['playback_id'] == token
        assert len(frames) == dispatches + (boundary == 'session')

    # Source failures keep the previous output. Once the seed is sounding,
    # downstream setup failures keep that output and its exact playback token.
    assert_preserved()
    reconciles = []
    if boundary == 'session' and outcome != 'rejected':
        def hold_reconcile(route):
            reconciles.append(urlsplit(route.request.url).path)
            route.abort('failed')

        page.route('**/radio/launch/*', hold_reconcile)
    route = stalled_routes.pop()
    if outcome == 'lost':
        route.abort('failed')
    elif outcome == 'malformed':
        route.fulfill(status=200, content_type='application/json', body='{')
    else:
        route.fulfill(json={'ok': False})
    page.wait_for_function('!Alpine.$data(document.querySelector(".radio-home")).busy')
    assert_preserved()
    assert len(requests) == 1, 'Do not repeat an uncertain launch'
    assert not ctx.radio.status()['active']
    if boundary == 'session' and outcome != 'rejected':
        # Lost delivery keeps the launch presentation pending and reconciles
        # the original launch ID via GET /radio/launch/<id> after loss, never
        # returning to seeds, resubmitting POST /radio/start or replaying audio.
        expected_reconcile = f"/radio/launch/{requests[0]['launch_id']}"
        assert len(reconciles) >= 1 and set(reconciles) == {expected_reconcile}
        expect(page.locator('.radio-seeds')).to_be_hidden()
        with page.expect_request(f'**{expected_reconcile}', timeout=10000) as retry_reconcile:
            pass
        assert urlsplit(retry_reconcile.value.url).path == expected_reconcile
        assert len(requests) == 1
        assert_preserved()


@pytest.mark.parametrize('outcome', ['lost'])
def test_unaccepted_stream_song_preserves_current_playback(
        generation_transport, generated_board_app, page, store, outcome):
    from tests.home_fixture_support import returning_listener

    base, _, _, frames = generation_transport
    _, ctx, _ = generated_board_app
    returning_listener(store, 'radio')
    seed = ctx._test_wheelhouse[0]
    started = ctx.radio.start(recording_key=seed['key'])
    page.goto(base + '/#radio')
    page.evaluate('entries => window.playbackController.play(entries)', started['entries'])
    page.wait_for_function('window.playbackController.state()?.paused === false')
    song = page.locator('.radio-direction[data-slot="1"] .radio-proposed-art').first
    expect(song).to_be_visible(timeout=15000)
    current = page.evaluate('window.playbackController.state().entry')
    dispatches, requests = len(frames), []

    def refuse_selection(route):
        data = route.request.post_data_json
        requests.append(data)
        if outcome == 'lost':
            route.abort('failed')
        elif outcome == 'stale':
            with ctx.radio.operation:
                for branch in ctx.radio.session.directions.slots:
                    if branch:
                        branch['tracks'] = [track for track in branch['tracks']
                                            if track['key'] != data['recording_key']]
            route.fulfill(json={'ok': False, 'stale': True})
        else:
            route.fulfill(json={'ok': False})

    page.route('**/radio/select', refuse_selection)
    with page.expect_request('**/radio/select'):
        song.click()
    page.wait_for_function('!Alpine.$data(document.querySelector(".radio-home")).switchSending')
    playback = page.evaluate('window.playbackController.state()')
    assert playback and playback['entry'] == current
    assert not playback['paused'] and not playback['starting']
    assert len(frames) == dispatches and len(requests) == 1
    assert ctx.radio.status()['active']


def test_save_keeps_loader_until_playlist_opens_without_a_confirmation_screen(generation_app, page, store, pytestconfig):
    from pathlib import Path
    from tests.browser.test_mixed_playback_browser import audio_fixture

    base, provider, bridge, frames = generation_app
    pending, errors = {}, []
    page.on('pageerror', lambda error: errors.append(str(error.stack)))
    page.context.on('page', lambda popup: popup.on('pageerror', lambda error: errors.append(str(error.stack))))
    page.context.route('https://i.ytimg.com/**', lambda route: route.fulfill(
        content_type='image/svg+xml', body='''<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128">
          <rect width="128" height="128" fill="#344861"/>
          <circle cx="64" cy="64" r="42" fill="#202b3c"/>
          <circle cx="64" cy="64" r="12" fill="#c2a06d"/>
        </svg>'''))
    page.route('**/local-test.wav', lambda route: route.fulfill(
        content_type='audio/wav', body=audio_fixture(5)))
    page.evaluate('''() => {
      const play = HTMLMediaElement.prototype.play;
      HTMLMediaElement.prototype.play = function (...args) {
        this.muted = true;
        return play.apply(this, args);
      };
    }''')

    page.evaluate('''() => window.playbackController.play([
      {source: 'local', mediaUrl: '/local-test.wav', title: 'Local track'}
    ])''')
    page.locator('audio').evaluate('audio => { audio.loop = true; }')
    assert page.evaluate('!document.querySelector("audio").paused')

    def hold_save(route):
        pending['response'] = route.fetch()
        pending['route'] = route

    page.route('**/home/generate', hold_save)
    page.evaluate('''() => {
      window.confirmationScreens = 0;
      new MutationObserver(records => {
        for (const record of records) for (const node of record.addedNodes) {
          if (node.nodeType === 1 && (node.matches('.gen-done') || node.querySelector('.gen-done')))
            window.confirmationScreens++;
        }
      }).observe(document.body, {childList: true, subtree: true});
    }''')
    popups = []
    page.on('popup', lambda popup: popups.append(popup))
    card = page.locator('#gen-wheelhouse')
    selected = _selected(card)
    expect(page.get_by_text('Your next mixes will appear as your library is prepared.', exact=True)).to_have_count(0)
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'mix-offers.png')
    card.locator('.gen-poster').focus()
    card.locator('.gen-play').click()
    try:
        deadline = time.monotonic() + 10
        while 'route' not in pending and time.monotonic() < deadline:
            page.wait_for_timeout(100)
        assert 'route' in pending, 'The save did not finish'
        assert page.evaluate('window.confirmationScreens') == 0
        expect(page.locator('.gen-done')).to_have_count(0)
        expect(card).to_be_visible()
        assert page.evaluate('document.querySelector("audio").paused')
        assert len(popups) == 1 and len(frames) == 1
        assert parse_qs(urlsplit(frames[0]['url']).query) == {
            'v': [selected[0]], 'list': [provider.created[0][0]], 'index': ['0']}
        expect(popups[0].locator('.gen-loader')).to_be_visible()
        expect(popups[0].locator('head link[rel="stylesheet"]')).to_have_count(1)
        assert popups[0].locator('head link[rel="stylesheet"]').get_attribute('href') == (
            page.locator('head link[rel="stylesheet"]').get_attribute('href'))
        assert popups[0].evaluate('''() => performance.getEntriesByType('resource')
          .filter(entry => new URL(entry.name).pathname.endsWith('.css'))
          .map(entry => new URL(entry.name).pathname)''') == ['/static/app-styles.css']
        expect(popups[0].locator('.gen-node')).to_have_count(len(selected))
        popups[0].wait_for_function('''() => [...document.querySelectorAll('.gen-node img')]
          .length > 0 && [...document.querySelectorAll('.gen-node img')].every(image => image.naturalWidth > 0)''')
        first_position = popups[0].locator('.gen-node').first.evaluate('node => node.style.transform')
        popups[0].wait_for_function('''previous => {
          const node = document.querySelector('.gen-node');
          return node.style.transform && node.style.transform !== previous;
        }''', arg=first_position)
        expect(page.locator('.gen-focus:visible, .gen-back:visible, .gen-track-sheet')).to_have_count(0)
        popups[0].screenshot(path=Path(pytestconfig.getoption('--output')) / 'mix-transition.png')
    finally:
        page.unroute('**/home/generate', hold_save)
        if 'route' in pending:
            pending.pop('route').fulfill(response=pending['response'])
    response = pending['response']
    assert response.headers.get('x-mix-playback') == '1'
    playlist = int(response.json()['playlist_url'].rsplit('/', 1)[1])
    remote = _published_queue(page, store, playlist, provider)
    assert [entry['videoId'] for entry in response.json()['entries']] == selected
    assert [track['videoId'] for track in provider._tracks[remote]] == selected
    _await_playback(page, remote)
    assert page.evaluate('document.querySelector("audio").paused')
    page.wait_for_url(base + response.json()['playlist_url'])
    expect(page.locator('#playlist-track-body > tr')).to_have_count(len(selected))
    expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute('data-vid', selected[0])
    assert page.evaluate('sessionStorage.getItem("tc-generated-playback")') is None
    assert page.evaluate('window.confirmationScreens') == 0
    expect(page.locator('.gen-done, [data-generated-playback]')).to_have_count(0)
    if not popups[0].is_closed():
        popups[0].wait_for_event('close', timeout=5000)
    assert popups[0].is_closed() and not errors
    assert len(provider.created) == 1 and len(frames) == 1
    assert bridge.now_playing['video_id'] == selected[0]
    assert page.evaluate('window.playbackController.state().entry.videoId') == selected[0]


def test_home_mix_saves_its_recipe_and_plays_the_visible_order(generation_app, page, store, pytestconfig):
    from pathlib import Path

    base, provider, bridge, frames = generation_app
    card = page.locator('#gen-wheelhouse')
    option = card.get_attribute('data-choice-option')
    assert option
    def _choice_items(request):
        data = request.post_data_json or {}
        return data.get('items', [data])

    with page.expect_response(lambda response: response.url.endswith('/home/listening-response')
            and any(item.get('kind') == 'visible' and item.get('option_id') == option
                    for item in _choice_items(response.request))) as shown:
        page.reload()
        card.scroll_into_view_if_needed()
    assert shown.value.status == 204
    selected = _selected(card)
    recipe = json.loads(card.locator('.gen-card-body').get_attribute('data-recipe'))
    assert any(item.get('option_id') == option and item.get('opportunity_id') == recipe['opportunity_id']
               for item in _choice_items(shown.value.request))
    popups = []
    page.on('popup', lambda popup: popups.append(popup))
    card.locator('.gen-poster').focus()
    with page.expect_response(lambda response: response.url.endswith('/home/generate')) as saved:
        card.locator('.gen-play').click()
    response = saved.value
    assert response.status == 200 and response.headers.get('x-mix-playback') == '1'
    playlist = int(response.json()['playlist_url'].rsplit('/', 1)[1])
    remote = _published_queue(page, store, playlist, provider)
    assert len(selected) > 1
    assert [track['videoId'] for track in provider._tracks[remote]] == selected
    assert provider.added == [(remote, selected[1:])]
    assert [entry['videoId'] for entry in response.json()['entries']] == selected
    _await_playback(page, remote)
    page.wait_for_url(base + response.json()['playlist_url'])
    assert len(popups) == 1
    # URL navigation commits before the old document's pagehide cleanup and
    # the browser's popup-close event necessarily finish. Observe that event
    # instead of sampling is_closed immediately after navigation.
    if not popups[0].is_closed():
        popups[0].wait_for_event('close')
    assert popups[0].is_closed()
    assert bridge.now_playing['video_id'] == selected[0]
    assert len(provider.created) == 1 and len(frames) == 1
    assert parse_qs(urlsplit(frames[0]['url']).query) == {'v': [selected[0]], 'list': [remote], 'index': ['0']}
    playlist = store.playlists.get_playlist_for_account(store.accounts.get_master_account().id, remote).id
    assert [row[1] for row in store.playlists.get_playlist_tracks_with_meta(playlist)] == selected
    scope = store.conn.execute('SELECT playlist_scope_id FROM playlists WHERE id=?', (playlist,)).fetchone()[0]
    assert store.playlist_recipes.get_recipe(scope)['model'] == recipe['model']
    expect(page.locator('#playlist-track-body > tr')).to_have_count(len(selected))
    expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute('data-vid', selected[0])
    # Native YouTube advances within its saved sequence; the app observes that
    # transition without issuing a second single-song navigation.
    bridge.observe_player({**bridge.now_playing, 'video_id': provider._tracks[remote][1]['videoId']},
                          seen_at=time.monotonic())
    expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute('data-vid', selected[1])
    assert len(frames) == 1
    expect(page.locator('main')).to_have_css('opacity', '1')
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'restored-mix-playlist.png', full_page=True)
    expect(page.locator('.gen-done')).to_have_count(0)
    # Starting the saved playlist again must retain its native full sequence.
    page.evaluate('window.playbackController.stop()')
    bridge.clear_players()
    page.wait_for_function('!window.playbackStatus.snapshot.now_playing')
    play = page.locator('.pl-actions > .playlist-play')
    expect(play).to_have_attribute('aria-label', 'Play')
    play.click()
    _await_playback(page, remote)
    assert len(frames) == 2
    assert parse_qs(urlsplit(frames[-1]['url']).query) == {'v': [selected[0]], 'list': [remote], 'index': ['0']}
    assert len(provider.created) == 1


def test_unknown_mix_save_preserves_offer_without_duplicate_save(generation_app, page, store):
    base, provider, _, frames = generation_app
    before = {row.id for row in store.playlists.get_playlists()}
    requests = []

    def lose_reply(route):
        requests.append(None)
        route.abort('failed')

    page.route(base + '/home/generate', lose_reply)
    page.route(base + '/home/generate/reconcile', lambda route: route.abort('failed'))
    card = page.locator('#gen-wheelhouse')
    selected = _selected(card)
    card.locator('.gen-poster').focus()
    with page.expect_popup() as transition:
        card.locator('.gen-play').click()
    expect(card.locator('.gen-play')).to_be_disabled()
    expect(card.locator('[data-generation-error]')).to_have_count(0)
    assert _selected(card) == selected
    expect(page.locator('.gen-done, .mix-launch-view, #navigation-error, .toast-err')).to_have_count(0)
    expect(page.locator('.gen-focus:visible, .gen-back:visible')).to_have_count(0)
    expect(page.get_by_text('This mix may already be saved.', exact=True)).to_have_count(0)
    expect(page.get_by_role('button', name='Check saved mix')).to_have_count(0)
    if not transition.value.is_closed():
        transition.value.wait_for_event('close', timeout=5000)
    assert transition.value.is_closed()
    assert requests == [None]
    assert len(provider.created) == 1 and len(frames) == 1
    assert parse_qs(urlsplit(frames[0]['url']).query) == {
        'v': [selected[0]], 'list': [provider.created[0][0]], 'index': ['0']}
    created = {row.id for row in store.playlists.get_playlists()} - before
    assert not created

    card.locator('.gen-play').evaluate("button => htmx.trigger(button, 'click')")
    page.wait_for_timeout(200)
    assert len(requests) == 1
    page.reload()
    card = page.locator('#gen-wheelhouse')
    expect(card.locator('.gen-play')).to_be_disabled()
    expect(card.locator('[data-generation-error]')).to_have_count(0)
    expect(page.get_by_text('Your next mixes will appear as your library is prepared.', exact=True)).to_have_count(0)
    assert _selected(card) == selected
    assert {row.id for row in store.playlists.get_playlists()} - before == created
    assert len(requests) == 1 and len(frames) == 1


def test_lost_mix_save_reply_opens_confirmed_playlist(generation_app, page, store):
    base, provider, bridge, frames = generation_app
    before = {row.id for row in store.playlists.get_playlists()}

    def lose_reply(route):
        assert route.fetch().status == 200
        route.abort('failed')

    page.route(base + '/home/generate', lose_reply)
    card = page.locator('#gen-wheelhouse')
    selected = _selected(card)
    card.locator('.gen-poster').focus()
    card.locator('.gen-play').click()

    # The receipt confirms the save even though the original XHR was lost.
    # A confirmed mix belongs on the ordinary playlist page, with one create.
    page.wait_for_url(lambda url: '/playlist/' in url, timeout=5000)
    expect(page.locator('#playlist-track-body > tr')).to_have_count(len(selected))
    assert len(provider.created) == 1
    assert len({row.id for row in store.playlists.get_playlists()} - before) == 1
    remote = provider.created[0][0]
    _await_playback(page, remote)
    assert bridge.now_playing['video_id'] == selected[0]
    assert len(frames) == 1


def test_rejected_mix_keeps_the_offer_available_without_a_result_screen(generation_app, page):
    base, provider, _, frames = generation_app
    card = page.locator('#gen-wheelhouse')
    selected = _selected(card)

    def no_selection(route):
        form = dict(parse_qs(route.request.post_data))
        form['tracks'] = ['[]']
        from urllib.parse import urlencode
        route.fulfill(response=route.fetch(post_data=urlencode(form, doseq=True)))

    page.route(base + '/home/generate', no_selection)
    card.locator('.gen-poster').focus()
    with page.expect_popup() as transition:
        card.locator('.gen-play').click()
    expect(card.locator('[data-generation-error]')).to_contain_text('No songs were saved.')
    expect(card.locator('.gen-play')).to_be_enabled()
    if not transition.value.is_closed():
        transition.value.wait_for_event('close', timeout=5000)
    assert _selected(card) == selected and transition.value.is_closed()
    expect(page.locator('.gen-focus:visible, .gen-done')).to_have_count(0)
    assert len(provider.created) == 1 and len(frames) == 1
    assert parse_qs(urlsplit(frames[0]['url']).query) == {
        'v': [selected[0]], 'list': [provider.created[0][0]], 'index': ['0']}


def test_mix_card_over_active_on_air_issues_its_save_and_opens_the_playlist_quickly(
        generation_transport, generated_board_app, page, store):
    """The save is simple CRUD, issued with the first song and never gated on it."""
    from tests.home_fixture_support import returning_listener

    base, provider, bridge, frames = generation_transport
    _, ctx, _ = generated_board_app
    returning_listener(store, 'radio')
    started = ctx.radio.start(recording_key=ctx._test_wheelhouse[0]['key'])
    page.goto(base)
    page.evaluate('entries => window.playbackController.play(entries)', started['entries'])
    page.wait_for_function('window.playbackController.state()?.paused === false')
    page.get_by_role('tab', name='On air', exact=True).click()
    expect(page.locator('.radio-session')).to_be_visible(timeout=15000)
    page.get_by_role('tab', name='Mix tapes', exact=True).click()
    page.locator('#gen-wheelhouse .gen-poster').focus()
    before_frames = len(frames)
    clicked = time.monotonic()
    with page.expect_response(lambda response: response.url.endswith('/home/generate'), timeout=15000) as saved:
        page.locator('#gen-wheelhouse .gen-play').click()
    result = saved.value.json()
    page.wait_for_url('**' + result['playlist_url'], timeout=15000)
    elapsed = time.monotonic() - clicked
    mix_id = int(result['playlist_url'].rsplit('/', 1)[1])
    assert store.playlists.get_playlist(mix_id) is not None
    assert not ctx.radio.status()['active']
    # One first-song dispatch only: the save never replays the sounding song.
    mix_frames = frames[before_frames:]
    assert len(mix_frames) == 1, mix_frames
    assert parse_qs(urlsplit(mix_frames[0]['url']).query).get('list') == ['PL_NEW_1']
    assert elapsed < 6, f'start-to-playlist took {elapsed:.2f}s'
