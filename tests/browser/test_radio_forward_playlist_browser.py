"""Forward playlist dispatch through the installed extension and shared player.

YouTube's page and provider responses are controlled; its public Up Next UI still
needs a live check. Browser tabs, MV3 transport, media and app routes run normally.
"""
from urllib.parse import parse_qs, urlsplit
from pathlib import Path

import pytest

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from tests.test_radio_playlist_mirror_playback import CONTEXT_FIELDS, CONTEXT_NAMES, DelayedMirror
from tests.home_fixture_support import returning_listener


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_duplicate_window_returns_to_the_original_player(installed_bridge, output_path):
    from playwright.sync_api import expect

    h = installed_bridge
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    main = h.context.new_page()
    main.goto(base + '/artists')
    main.wait_for_function('!!window.playbackController')
    main.evaluate('window.originalPlayer = window.playbackController')
    extra = h.context.new_page()
    extra.goto(base + '/playlists')
    expect(extra.get_by_role('button', name='Use the other tab')).to_be_enabled()
    with h.context.expect_page() as window:
        h.worker.evaluate("chrome.windows.create({url: 'about:blank'})")
    duplicate = window.value
    duplicate.set_viewport_size({'width': 1440, 'height': 900})
    duplicate.goto(base + '/#radio')
    poster = duplicate.get_by_role('button', name='Use the other tab')
    expect(poster).to_be_enabled()
    duplicate.evaluate('document.fonts.ready')
    duplicate.screenshot(path=Path(output_path) / 'duplicate-window.png')
    with duplicate.expect_event('close'):
        poster.press('Enter')
    assert main.evaluate('window.originalPlayer === window.playbackController')
    assert main.url == base + '/artists'
    expect(extra.get_by_role('button', name='Use the other tab')).to_be_visible()
    assert h.worker.evaluate('chrome.tabs.query({active: true, lastFocusedWindow: true})')[0]['url'] == main.url


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('dual_source', [True, False], ids=['youtube-copy', 'local-only-opener'])
def test_on_air_youtube_preference_and_local_opener_handoff(installed_bridge, tmp_path, monkeypatch, dual_source):
    from tests.browser.test_mixed_playback_browser import audio_fixture
    from tests.test_local_source_storage import snapshot
    from tests.test_playlist_mirroring import MirrorClient
    from yt_playlist.library.local_audio_files import file_revision
    from yt_playlist.repos import track_sources

    h = installed_bridge
    ctx = h.app.state.ctx
    saved = snapshot(tmp_path)
    # Long, silent local audio lets us inspect actual ownership before ending
    # the song deliberately. No media APIs are mocked in the app player.
    path = tmp_path / '0.wav'
    path.write_bytes(audio_fixture(60, silent=True))
    saved['files']['local-file-0'].update(revision=file_revision(path.stat()), duration=60)
    ctx.local_music._publish(saved)
    local = h.store.conn.execute("SELECT id,recording_id FROM track_sources WHERE local_id='local-file-0'").fetchone()
    for index in range(4):
        h.store.tracks.upsert_track(f'source{index:05d}', f'Song {index}', f'Artist {index}',
                                    duration_s=180, available=True)
    if dual_source:
        with h.store.conn:
            track_sources.reassign(h.store.conn, 'source00000', local['recording_id'])
            h.store.conn.execute('UPDATE track_sources SET playback_preferred=(id=?) WHERE recording_id=?',
                                 (local['id'], local['recording_id']))
    remote = MirrorClient()
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: remote})
    rows = h.store.radio_catalog.starter_library_tracks(600)
    seed = next(row for row in rows if row['recording_id'] == local['recording_id'])
    by_video = {row['video_id']: row for row in rows if row['video_id']}
    successors = [by_video[f'source{index:05d}'] for index in range(1, 4)]
    monkeypatch.setattr(
        ctx.radio.policy,
        'next_track',
        lambda view: next(
            (t for t in successors if t['key'] not in {row['key'] for row in view.selected}),
            None,
        ),
    )
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.goto(base + '/artists')
    music = _music(h, '?playing=true&v=prior')
    primary_player = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    music.route('https://music.youtube.com/watch?*', lambda route: route.fulfill(
        content_type='text/html', body=primary_player))
    requests = []
    page.on('request', lambda request: requests.append(request.post_data_json)
            if urlsplit(request.url).path == '/play' else None)
    started = ctx.radio.start(recording_key=seed['key'])
    assert started['entries'][0]['source'] == ('youtube' if dual_source else 'local')
    page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
    if dual_source:
        music.wait_for_url('**/watch?v=source00000&list=PL_MIRROR_1&index=0&tcPlayback=*', timeout=20000)
        music.wait_for_function('window.fixture && window.__tcNowPoller')
        _sample(h, music)
    else:
        page.wait_for_function('''() => window.playbackController.state()?.entry.source === 'local'
            && !window.playbackController.state().paused && !window.playbackController.state().starting''')
        h.eventually(lambda: 'PL_MIRROR_1' in remote.playlists)
        assert not requests  # Queue preparation must never take audio ownership.
        assert music.evaluate('document.querySelector("video").paused')
        h.eventually(lambda: [item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']] == [
            'source00001', 'source00002'])
    page.wait_for_function('window.playbackController.state()?.paused === false')
    h.eventually(lambda: ctx.radio.session.position == 0)
    if dual_source:
        h.eventually(lambda: len(remote.playlists['PL_MIRROR_1']['tracks']) == 3)
        music.evaluate('''() => {
            fixture.videoId = 'source00001';
            fixture.title = 'Song 1';
            const url = new URL(location.href);
            url.searchParams.set('v', fixture.videoId);
            url.searchParams.set('index', '1');
            history.replaceState({}, '', url);
            fixture.setBar(); fixture.setRating(); fixture.setMedia(); fixture.sample();
        }''')
        _sample(h, music)
    else:
        page.evaluate('document.querySelector("audio").currentTime = 59.9')
        music.wait_for_url('**/watch?v=source00001&list=PL_MIRROR_1&index=0&tcPlayback=*', timeout=20000)
        music.wait_for_function('window.fixture && window.__tcNowPoller')
        _sample(h, music)
    page.wait_for_function('''() => window.playbackController.state()?.index === 1
        && !window.playbackController.state().paused && !window.playbackController.state().starting''', timeout=15000)
    assert page.evaluate('Array.from(document.querySelectorAll("audio")).every(audio => audio.paused)')
    assert music.evaluate('!document.querySelector("video").paused')
    h.eventually(lambda: ctx.radio.session.position == 1)
    assert [track['key'] for track in ctx.radio.session.heard] == [seed['key'], by_video['source00001']['key']]
    h.eventually(lambda: len([row for row in h.store.history.play_events_since(0)
                             if row['video_id'] == 'source00001']) == 1)
    assert remote.creations == 1
    expected_recordings = [
        seed['recording_id'], *(by_video[f'source{n:05d}']['recording_id'] for n in range(1, 4))]
    h.eventually(lambda: [item['recording_id'] for item in h.store.playlists.device_playlist(started['local_id'])['entries']] == expected_recordings)
    music.close()
    page.close()


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('context_fields', [()], ids=['retained-player'])
def test_on_air_forward_playlist_survives_delayed_indexing_and_first_transition(
        installed_bridge, monkeypatch, context_fields):
    retained_old_player = len(context_fields) < 2
    h = installed_bridge
    ctx = h.app.state.ctx
    remote = DelayedMirror()
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: remote})
    for index in range(5):
        h.store.tracks.upsert_track(f'forward{index:04d}', f'Song {index}', f'Artist {index}',
                                    duration_s=180, available=True)
    rows = {row['video_id']: row for row in h.store.radio_catalog.starter_library_tracks(600)}
    successors = [rows[f'forward{index:04d}'] for index in range(1, 5)]
    pick_next = lambda view: next(
        (t for t in successors if t['key'] not in {row['key'] for row in view.selected}),
        None,
    )
    monkeypatch.setattr(ctx.radio.policy, 'next_track', pick_next)
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    if retained_old_player:
        # The December 2 live report kept a document opened before occurrence
        # IDs were added to /play. Restarting Python cannot replace that JS.
        fields = 'playlistId: entry.playlistId ?? null, occurrenceId: entry.occurrenceId ?? null,'
        retained_fields = ', '.join(f'{field}: entry.{field} ?? null' for field in context_fields)
        def _old_player_bundle(route):
            body = route.fetch().text()
            assert body.count(fields) == 1
            route.fulfill(content_type='text/javascript',
                          body=body.replace(fields, retained_fields + ',' if retained_fields else ''))
        page.route('**/static/app-shell.js*', _old_player_bundle)
    page.goto(base + '/artists')
    page.wait_for_function('!!window.playbackController')
    music = _music(h, '?playing=true&v=prior')
    primary_player = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    music.route('https://music.youtube.com/watch?*', lambda route: route.fulfill(
        content_type='text/html', body=primary_player))
    if retained_old_player:
        page.evaluate('window.__retainedPlayer = window.playbackController')
        h.restart_backend()
        ctx = h.app.state.ctx
        monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: remote})
        monkeypatch.setattr(ctx.radio.policy, 'next_track', pick_next)
        assert page.evaluate('window.__retainedPlayer === window.playbackController')
    navigations = []
    music.on('framenavigated', lambda frame: navigations.append(frame.url) if frame == music.main_frame else None)
    started = ctx.radio.start(recording_key=rows['forward0000']['key'])
    initial = h.store.playlists.device_playlist(started['local_id'])['entries']
    assert len(initial) == 1 and initial[0]['recording_id'] == rows['forward0000']['recording_id']
    requests = []
    page.on('request', lambda request: requests.append(request.post_data_json)
            if urlsplit(request.url).path == '/play' else None)
    page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
    music.wait_for_url('**/watch?v=forward0000&list=PL_MIRROR_1&index=0&tcPlayback=*', timeout=20000)
    music.wait_for_function('window.fixture && window.__tcNowPoller')
    _sample(h, music)
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        return state?.index === 0 && !state.paused && !state.starting;
    }''', timeout=15000)
    h.eventually(lambda: len(remote.playlists['PL_MIRROR_1']['tracks']) == 3)
    prepared = h.store.playlists.device_playlist(started['local_id'])['entries']
    assert len(prepared) == 3 and prepared[:1] == initial
    assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == [
        'forward0000', 'forward0001', 'forward0002']

    music.evaluate('''() => {
        fixture.videoId = 'forward0001';
        fixture.title = 'Song 1';
        const url = new URL(location.href);
        url.searchParams.set('v', fixture.videoId);
        url.searchParams.set('index', '1');
        history.replaceState({}, '', url);
        fixture.setBar(); fixture.setRating(); fixture.setMedia(); fixture.sample();
    }''')
    _sample(h, music)
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        return state?.index === 1 && !state.paused && !state.starting;
    }''', timeout=15000)
    h.eventually(lambda: len(remote.playlists['PL_MIRROR_1']['tracks']) == 4)
    continued = h.store.playlists.device_playlist(started['local_id'])['entries']
    assert len(continued) == 4 and continued[:3] == prepared
    assert len({row['id'] for row in continued}) == 4
    assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == [
        'forward0000', 'forward0001', 'forward0002', 'forward0003']
    watch = [parse_qs(urlsplit(url).query) for url in navigations if '/watch?' in url]
    assert [query['v'][0] for query in watch] == ['forward0000', 'forward0001']
    assert all(query['list'] == ['PL_MIRROR_1'] for query in watch)
    if retained_old_player:
        # The original document and player remain loaded through launch and
        # transition. Server recovery must not depend on refreshing either.
        assert len(requests) == 1
        assert all({field for field in ('playlistId', 'occurrenceId') if field in request} == set(context_fields)
                   for request in requests)
        assert page.evaluate('window.__retainedPlayer === window.playbackController')
    assert remote.creations == 1 and 2 <= remote.writes <= 3, {
        'creations': remote.creations, 'writes': remote.writes,
        'playlists': list(remote.playlists.keys()),
    }
    assert len(h.store.playlists.device_playlist(started['local_id'])['entries']) == 4
    music.close()
    page.close()


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('on_air_visible,pointer_next', [
    (False, True),
], ids=['another-page-after-pointer-next'])
def test_native_autoplay_adopts_second_and_third_songs_without_dispatch(
        installed_bridge, monkeypatch, on_air_visible, pointer_next):
    from playwright.sync_api import expect

    h = installed_bridge
    ctx = h.app.state.ctx
    returning_listener(h.store, 'radio')
    remote = DelayedMirror()
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: remote})
    for index in range(6):
        h.store.tracks.upsert_track(f'native{index:04d}', f'Song {index}', f'Artist {index}',
                                    duration_s=180, available=True)
    rows = {row['video_id']: row for row in h.store.radio_catalog.starter_library_tracks(600)}
    successors = [rows[f'native{index:04d}'] for index in range(1, 6)]
    monkeypatch.setattr(
        ctx.radio.policy,
        'next_track',
        lambda view: next(
            (t for t in successors if t['key'] not in {row['key'] for row in view.selected}),
            None,
        ),
    )
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.goto(base + ('/#radio' if on_air_visible else '/artists'))
    page.wait_for_function('!!window.playbackController')
    page.evaluate('window.__retainedPlayer = window.playbackController')
    music = _music(h, '?playing=true&v=prior')
    # This On Air queue belongs to the primary account. Keep the native player
    # on that account as well; the lifecycle fixture defaults to a second brand.
    primary_player = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    # A retained queue selection can lag several songs behind the player. This
    # must not suppress actual audio confirmation or the next song's highlight.
    primary_player += '''<script>
      const staleQueue = document.createElement('ytmusic-player-queue');
      staleQueue.queue = {store: {store: {getState: () => ({queue: {
        selectedItemIndex: 0, items: [{playlistPanelVideoRenderer: {
          videoId: 'previous-song', navigationEndpoint: {watchEndpoint: {playlistId: 'PL_MIRROR_1', index: 0}}
        }}]
      }})}}};
      document.body.append(staleQueue);
      const app = document.createElement('ytmusic-app');
      app.polymerController = {};
      document.body.append(app);
      app.addEventListener('yt-navigate', event => {
        const {index, videoId} = event.detail.endpoint.watchEndpoint;
        fixture.videoId = videoId;
        fixture.title = 'Song ' + index;
        const url = new URL(location.href);
        url.searchParams.set('v', fixture.videoId);
        url.searchParams.set('index', index);
        history.replaceState({}, '', url);
        fixture.setBar(); fixture.setRating(); fixture.setMedia(); fixture.sample();
      });
    </script>'''
    music.route('https://music.youtube.com/watch?*', lambda route: route.fulfill(
        content_type='text/html', body=primary_player))
    started = ctx.radio.start(recording_key=rows['native0000']['key'])
    dispatches = []
    page.on('request', lambda request: dispatches.append(request.post_data_json)
            if urlsplit(request.url).path == '/play' else None)
    page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
    music.wait_for_url('**/watch?v=native0000&list=PL_MIRROR_1&index=0&tcPlayback=*', timeout=20000)
    music.wait_for_function('window.fixture && window.__tcNowPoller')
    _sample(h, music)
    page.wait_for_function('window.playbackController.state()?.paused === false')
    h.eventually(lambda: ctx.radio.session.position == 0)
    initial_token = h.bridge.now_playing['playback_id']
    if pointer_next:
        h.eventually(lambda: len(remote.playlists['PL_MIRROR_1']['tracks']) == 3)
        page.get_by_role('button', name='Next / skip', exact=True).click()
        music.wait_for_function("fixture.videoId === 'native0001'")
        _sample(h, music)
        page.wait_for_function('''() => window.playbackController.state()?.entry.videoId === 'native0001'
            && !window.playbackController.state().starting && !window.playbackController.state().paused''')
        h.eventually(lambda: ctx.radio.session.position == 1)
        assert h.bridge.now_playing['playback_id'] == initial_token
    # An old controller can survive navigation/backend restart. Its obsolete
    # timeout request must not consume an occurrence whose media is playing.
    current = ctx.radio.session.position
    occurrence = page.evaluate('window.playbackController.state().entry.occurrenceId')
    # #2003 starts successor preparation after the first playing acknowledgement.
    # Observe its completed initial queue before testing that rejected timeout
    # requests leave that queue untouched.
    h.eventually(lambda: len(h.store.playlists.device_playlist(started['local_id'])['entries']) == current + 3
                 and len(remote.playlists['PL_MIRROR_1']['tracks']) == current + 3)
    saved = h.store.playlists.device_playlist(started['local_id'])
    for reason in (None, 'startup_timeout'):
        rejected = page.request.post(base + '/radio/continue', data={
            'episode_id': started['episode_id'], 'occurrence_id': occurrence,
            'unplayed': True, 'unplayed_reason': reason,
        }).json()
        assert not rejected['ok'] and rejected['entries'] == []
    assert ctx.radio.session.position == current
    assert h.store.playlists.device_playlist(started['local_id']) == saved
    assert page.evaluate('window.playbackController.state().entry.occurrenceId') == occurrence
    assert not page.evaluate('window.playbackController.state().paused')
    assert music.evaluate('!document.querySelector("video").paused')
    token = h.bridge.now_playing['playback_id']
    initial_requests = len(dispatches)  # Pending mirror reads can retry before the first dispatch.
    music.evaluate('window.__retainedMusic = fixture')
    other = h.context.new_page()
    other.goto(base + '/artists')
    poster = other.get_by_role('button', name='Use the other tab')
    expect(poster).to_be_enabled()
    assert other.evaluate('window.playbackController === undefined')
    for index in ((2, 3) if pointer_next else (1, 2)):
        # Actual in-document autoplay: keep the media, document token and native
        # playlist; change its current item without an end packet or /play.
        music.evaluate('''index => {
            fixture.videoId = 'native' + String(index).padStart(4, '0');
            fixture.title = 'Song ' + index;
            const url = new URL(location.href);
            url.searchParams.set('v', fixture.videoId);
            url.searchParams.set('index', index);
            history.replaceState({}, '', url);
            fixture.setBar(); fixture.setRating(); fixture.setMedia(); fixture.sample();
        }''', index)
        _sample(h, music)
        h.eventually(lambda: (h.bridge.now_playing or {}).get('video_id') == f'native{index:04d}',
                     message=lambda: repr(h.bridge.now_playing))
        from yt_playlist.web.context import Ctx
        native = Ctx.playback_commands(ctx).native_radio_entry(h.bridge.now_playing)
        assert native is not None or ctx.radio.session.position == index, {
            'playing': h.bridge.now_playing, 'position': ctx.radio.session.position,
            'local_id': ctx.radio.session.local_id, 'native': native,
            'state': page.evaluate('window.playbackController.state()'),
            'mirror': h.store.youtube.mirror_state(started['local_id']),
        }
        page.wait_for_function('''index => {
            const state = window.playbackController.state();
            return state?.index === index && state.entry.title === 'Song ' + index && !state.paused;
        }''', arg=index, timeout=15000)
        expect(page.locator('.hs-now-title')).to_have_text(f'Song {index}')
        expect(poster).to_be_visible()
        if on_air_visible:
            expect(page.locator('tr.radio-playing')).to_have_attribute('data-recording-key', rows[f'native{index:04d}']['key'])
        h.eventually(lambda: ctx.radio.session.position == index and
                     len(remote.playlists['PL_MIRROR_1']['tracks']) == index + 3)
        assert ctx.radio.session.transition == index
        assert [track['key'] for track in ctx.radio.session.heard] == [
            rows[f'native{prior:04d}']['key'] for prior in range(index + 1)]
        # A delayed old end shares the same token but cannot finish this song.
        h.bridge.track_ended(f'native{index - 1:04d}', token)
        _sample(h, music)
        h.eventually(lambda: len([row for row in h.store.history.play_events_since(0)
                                 if row['video_id'] == f'native{index:04d}']) == 1)
        assert music.evaluate('window.__retainedMusic === fixture && !document.querySelector("video").paused')
        assert page.evaluate('window.__retainedPlayer === window.playbackController')
        assert len(dispatches) == initial_requests
        assert {request['url'].rsplit('=', 1)[-1] for request in dispatches} == {'native0000'}
        assert h.bridge.now_playing['playback_id'] == token

    assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == [
        f'native{index:04d}' for index in range(6 if pointer_next else 5)]
    assert remote.creations == 1 and (4 if pointer_next else 3) <= remote.writes <= (5 if pointer_next else 4), {
        'creations': remote.creations, 'writes': remote.writes,
        'playlists': list(remote.playlists.keys()),
    }
    assert len(h.store.playlists.device_playlist(started['local_id'])['entries']) == (6 if pointer_next else 5)
    with other.expect_event('close'):
        poster.click()
    assert page.evaluate('window.__retainedPlayer === window.playbackController')
    assert h.worker.evaluate('chrome.tabs.query({active: true, currentWindow: true})')[0]['url'] == page.url
    music.close()
    page.close()


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_failed_on_air_occurrence_remains_in_the_visible_native_queue(installed_bridge, monkeypatch):
    from playwright.sync_api import expect

    h = installed_bridge
    ctx = h.app.state.ctx
    returning_listener(h.store, 'radio')
    remote = DelayedMirror()
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: remote})
    for index in range(6):
        h.store.tracks.upsert_track(f'failedq{index:04d}', f'Queue song {index}', f'Artist {index}',
                                    duration_s=180, available=True)
    rows = {row['video_id']: row for row in h.store.radio_catalog.starter_library_tracks(600)}
    successors = tuple(rows[f'failedq{index:04d}'] for index in range(1, 6))
    monkeypatch.setattr(ctx.radio.policy, 'next_track', lambda view: next(
        (row for row in successors if row['key'] not in {saved['key'] for saved in view.selected}), None))
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.goto(base + '/#radio')
    music = _music(h, '?playing=true&v=prior')
    primary_player = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    music.route('https://music.youtube.com/watch?*', lambda route: route.fulfill(
        content_type='text/html', body=primary_player))
    started = ctx.radio.start(recording_key=rows['failedq0000']['key'])
    page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
    music.wait_for_url('**/watch?v=failedq0000&list=PL_MIRROR_1&index=0&tcPlayback=*', timeout=20000)
    music.wait_for_function('window.fixture && window.__tcNowPoller')
    _sample(h, music)
    page.wait_for_function('window.playbackController.state()?.paused === false')
    h.eventually(lambda: ctx.radio.session.position == 0)
    failed = ctx.radio.recordings.entries(ctx.radio.session, position=1, count=1)[0]
    continued = page.request.post(base + '/radio/continue', data={
        'episode_id': started['episode_id'], 'occurrence_id': failed['occurrenceId'],
        'unplayed': True, 'unplayed_reason': 'media_unsupported',
    }).json()
    assert continued['ok']
    music.evaluate('''() => {
        fixture.videoId = 'failedq0002'; fixture.title = 'Queue song 2';
        const url = new URL(location.href);
        url.searchParams.set('v', fixture.videoId); url.searchParams.set('index', 2);
        history.replaceState({}, '', url);
        fixture.setBar(); fixture.setRating(); fixture.setMedia(); fixture.sample();
    }''')
    _sample(h, music)
    page.wait_for_function('window.playbackController.state()?.entry.videoId === "failedq0002"')
    h.eventually(lambda: ctx.radio.session.position == 2)
    expect(page.locator('.radio-history .ptitle')).to_have_text(['Queue song 0', 'Queue song 1', 'Queue song 2'])
    expect(page.locator('tr.radio-playing')).to_have_attribute('data-recording-key', rows['failedq0002']['key'])
    expect(page.locator('.hs-now-title')).to_have_text('Queue song 2')
    expect(page.locator('.radio-history [data-radio-position="1"]')).to_be_enabled()
    assert [track['key'] for track in ctx.radio.session.heard] == [
        rows['failedq0000']['key'], rows['failedq0002']['key']]
    assert [track['videoId'] for track in remote.playlists['PL_MIRROR_1']['tracks']][:3] == [
        'failedq0000', 'failedq0001', 'failedq0002']
    music.close()
    page.close()


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_on_air_advances_when_native_queue_empty_and_watch_endpoint_missing(installed_bridge, monkeypatch):
    """Regression for #2449: empty native queue + missing currentVideoEndpoint must still refresh and advance via playback_ended -> enforceNext."""
    from playwright.sync_api import expect

    h = installed_bridge
    ctx = h.app.state.ctx
    returning_listener(h.store, 'radio')
    remote = DelayedMirror()
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: remote})
    for index in range(4):
        h.store.tracks.upsert_track(f'emptyq{index:05d}', f'Empty queue song {index}', f'Artist {index}',
                                    duration_s=180, available=True)
    rows = {row['video_id']: row for row in h.store.radio_catalog.starter_library_tracks(600)}
    successors = tuple(rows[f'emptyq{index:05d}'] for index in range(1, 4))
    monkeypatch.setattr(ctx.radio.policy, 'next_track', lambda view: next(
        (row for row in successors if row['key'] not in {saved['key'] for saved in view.selected}), None))
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.goto(base + '/#radio')
    music = _music(h, '?playing=true&v=prior')
    primary_player = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    # Simulate YouTube Music launching with nativeSongs=0 and missing currentVideoEndpoint,
    # and never populating nativeIds even after handleQueueUpdateCommand so song 1 finishes
    # with an empty native queue.
    empty_queue_script = '''<script>
      fixture.title = 'Empty queue song ' + Number(fixture.videoId.slice(-5));
      fixture.setBar(); fixture.setMedia();
      fixture.refreshCommands = [];
      fixture.watchCommands = [];
      const queue = document.createElement('ytmusic-player-queue');
      queue.queue = {store: {store: {getState: () => ({queue: {
        selectedItemIndex: -1, autoplay: false, items: []
      }})}}};
      document.body.append(queue);
      const app = document.createElement('ytmusic-app');
      app.polymerController = {
        getState: () => ({playerPage: {playerPageWatchNextResponse: {}}}),
        handleQueueUpdateCommand(command) {
          fixture.refreshCommands.push(command);
        }
      };
      app.addEventListener('yt-navigate', async event => {
        const watch = event.detail.endpoint.watchEndpoint;
        fixture.watchCommands.push(watch);
        fixture.videoId = watch.videoId;
        fixture.playlist = watch.playlistId;
        fixture.title = 'Empty queue song ' + Number(watch.videoId.slice(-5));
        const url = new URL(location.href);
        url.searchParams.set('v', watch.videoId);
        url.searchParams.set('list', watch.playlistId);
        url.searchParams.set('index', watch.index);
        history.replaceState({}, '', url);
        const video = document.querySelector('video');
        video.playbackRate = 1;
        video.currentTime = 0;
        fixture.setBar(); fixture.setRating(); fixture.setMedia(); fixture.sample();
        await video.play();
      });
      document.body.append(app);
    </script>'''
    music.route('https://music.youtube.com/watch?*', lambda route: route.fulfill(
        content_type='text/html', body=primary_player + empty_queue_script))
    started = ctx.radio.start(recording_key=rows['emptyq00000']['key'])
    page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
    music.wait_for_url('**/watch?v=emptyq00000&list=PL_MIRROR_1&index=0&tcPlayback=*', timeout=20000)
    music.wait_for_function('window.fixture && window.__tcNowPoller')
    _sample(h, music)
    page.wait_for_function('window.playbackController.state()?.paused === false')
    h.eventually(lambda: ctx.radio.session.position == 0 and len(remote.playlists['PL_MIRROR_1']['tracks']) >= 2)
    # 1. Extension must issue handleQueueUpdateCommand directly instead of waiting on currentVideoEndpoint.
    music.wait_for_function('fixture.refreshCommands.length >= 1', timeout=15000)
    watch = music.evaluate('fixture.refreshCommands[0].queueUpdateCommand.fetchContentsCommand.watchEndpoint')
    assert watch == {'videoId': 'emptyq00000', 'playlistId': 'PL_MIRROR_1'}
    # 2. When song 1 reaches natural `ended` with nativeSongs=0, extension emits playback_ended
    #    and backend replies with enforceNext so song 2 starts playing automatically.
    music.evaluate('''() => {
      const video = document.querySelector('video');
      video.loop = false;
      video.playbackRate = 16;
    }''')
    try:
        music.wait_for_function('fixture.videoId === "emptyq00001" && !document.querySelector("video").paused', timeout=15000)
    except Exception:
        diag = {
            'music': music.evaluate('''() => ({
                videoId: fixture.videoId, playlist: fixture.playlist,
                paused: document.querySelector('video').paused, ended: document.querySelector('video').ended,
                currentTime: document.querySelector('video').currentTime, duration: document.querySelector('video').duration,
                refreshCommands: fixture.refreshCommands, watchCommands: fixture.watchCommands,
                companion: window.__tcRadioSession?.inspect?.(),
            })'''),
            'bridge': h.bridge.now_playing,
            'queue_command': repr(getattr(ctx.radio.session.delivery, 'last_request', None)),
            'session_pos': ctx.radio.session.position if ctx.radio.session else None,
        }
        raise AssertionError(f'Empty-queue transition timed out: {diag}')
    page.wait_for_function('window.playbackController.state()?.entry.videoId === "emptyq00001"', timeout=15000)
    expect(page.locator('.hs-now-title')).to_have_text('Empty queue song 1')
    h.eventually(lambda: ctx.radio.session.position == 1)
    watches = music.evaluate('fixture.watchCommands')
    assert len(watches) == 1
    assert watches[0] == {'videoId': 'emptyq00001', 'playlistId': 'PL_MIRROR_1', 'index': 1}
    music.close()
    page.close()
