"""Independent saved-header continuation through the installed MV3 extension."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE
from tests.test_playlist_mirroring import MirrorClient


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_repaired_saved_mix_header_keeps_native_successors(
        installed_bridge, monkeypatch, pytestconfig):
    h = installed_bridge
    provider = MirrorClient()
    monkeypatch.setattr(h.app.state.ctx, 'client_provider', lambda: {h.main: provider})
    expected = ['header0000', 'header0001', 'header0002']
    entries = []
    for index, video in enumerate(expected):
        source = h.store.tracks.upsert_track(video, f'Song {index}', f'Artist {index}',
                                            duration_s=180, available=True)
        entries.append((source, h.store.tracks.catalog_subject(source)['recording_id'], None))
    playlist = h.store.playlists.create_device_playlist(
        'Chosen Mix Tape', entries, account_id=h.main, generated=True)
    assert h.store.playlists.reconcile_mirror(playlist, {h.main: provider}) == 'confirmed'
    state = h.store.playlists.mirror_state(playlist)
    remote = state['provider_playlist_id']
    saved = h.store.playlists.device_playlist(playlist)
    baseline = json.loads(state['mirror_baseline'])
    baseline['items'] = []
    assert h.store.playlists.repository.confirm_mirror(playlist, baseline)
    assert h.store.playlists.repository.set_mirror_attempt(
        playlist, state['local_revision'],
        {'kind': 'conflict', 'reason': 'interrupted_update', 'observed_at': 1})
    provider.playlists[remote]['tracks'] = provider.playlists[remote]['tracks'][:1]
    assert h.store.playlists.playback_plan(playlist) == {'kind': 'local'}

    artifacts = Path(pytestconfig.getoption('--output'))
    artifacts.mkdir(parents=True, exist_ok=True)
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")

    def native_page():
        queue = [row['videoId'] for row in provider.playlists[remote]['tracks']]
        script = NATIVE_QUEUE.replace('__INITIAL_QUEUE__', json.dumps(queue)).replace(
            '__HOLD_REFRESH__', 'false')
        return primary + '''<script>
          fixture.title = 'Song ' + Number(fixture.videoId.slice(-4));
          fixture.setBar(); fixture.setMedia();
        </script>''' + script

    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.set_viewport_size({'width': 1600, 'height': 1100})
    page.goto(f'{base}/playlists')
    page.get_by_role('button', name='Generated playlists').click()
    playlist_link = page.locator('a.ptitle:visible').filter(has_text='Chosen Mix Tape').first
    expect(playlist_link).to_be_visible()
    page.screenshot(path=artifacts / 'saved-mix-discovery.png', full_page=True)
    playlist_link.click()
    expect(page.get_by_role('heading', name='Chosen Mix Tape', exact=True)).to_be_visible()
    h.eventually(lambda: bool(h.app.state.ctx.music_player.clients))
    music = _music(h, '?v=prior')
    _sample(h, music)
    h.music_content['render'] = native_page
    music.route('https://music.youtube.com/fixture-playlist', lambda route: route.fulfill(
        json=[row['videoId'] for row in provider.playlists[remote]['tracks']]))
    dispatches = []
    page.on('request', lambda request: dispatches.append(request.post_data_json)
            if urlsplit(request.url).path == '/play' else None)
    page.screenshot(path=artifacts / 'saved-mix-needs-repair.png', full_page=True)
    with page.expect_response(lambda response: urlsplit(response.url).path == '/api/music/play') as launch:
        page.locator('.pl-actions > .playlist-play').click()
    assert launch.value.status == 200
    result = launch.value.json()
    assert result['status'] == 'playing', result
    music.wait_for_url('**/watch?v=header0000&list=*&index=0&tcPlayback=*', timeout=20000)
    music.wait_for_function('window.fixture && window.__tcNowPoller')
    _sample(h, music)
    page.wait_for_function('''() => {
      const current = window.playbackController.state();
      return current?.entry.videoId === 'header0000' && !current.starting && !current.paused;
    }''', timeout=15000)
    assert [row['videoId'] for row in provider.playlists[remote]['tracks']] == expected
    assert music.evaluate('fixture.nativeIds') == expected
    assert h.store.playlists.device_playlist(playlist) == saved
    assert parse_qs(urlsplit(music.url).query)['list'] == [remote]
    assert len(dispatches) == 1
    expect(page.locator('.pl-actions > .playlist-play')).to_have_attribute('aria-label', 'Pause')
    expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute('data-vid', expected[0])
    page.screenshot(path=artifacts / 'saved-mix-first-song.png', full_page=True)
    # Seek actual, seekable fixture media near its end. The ordinary media
    # ended event and Music's native queue then choose the successor.
    music.evaluate('''async () => {
      const video = document.querySelector('video');
      video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
      await video.play();
      video.loop = false;
      video.currentTime = video.duration - .3;
    }''')
    _sample(h, music)
    h.eventually(lambda: (h.bridge.now_playing or {}).get('video_id') == expected[1], timeout=20)
    # Inspect settled bridge and shared state before asserting the rendered
    # successor, so a failed handoff leaves reviewable diagnostic evidence.
    page.wait_for_function('''() => {
      const state = window.playbackStatus.snapshot;
      return state?.now_playing?.video_id === 'header0001';
    }''', timeout=15000)
    page.screenshot(path=artifacts / 'saved-mix-native-successor.png', full_page=True)
    evidence = {
        'launch': result, 'playlist_id': playlist, 'provider_id': remote,
        'expected_order': expected, 'native_order': music.evaluate('fixture.nativeIds'),
        'music_url': music.url, 'dispatches': list(dispatches),
        'player': page.evaluate('window.playbackController.state()'),
        'bridge': h.bridge.now_playing,
        'highlighted_occurrence': page.locator('#playlist-track-body > tr.now-playing').evaluate_all(
            'rows => rows.map(row => ({video: row.dataset.vid, occurrence: row.dataset.occurrence}))'),
        'now_playing_title': page.locator('.hs-now-title').inner_text(),
        'saved_occurrences': h.store.playlists.device_playlist(playlist),
        'media': music.evaluate('''() => ({paused: document.querySelector('video').paused,
          position: document.querySelector('video').currentTime,
          video_id: fixture.videoId, watchCommands: fixture.watchCommands})'''),
        'transport': 'ordinary saved header, real HTTP/socket and MV3; controlled provider/Music media',
    }
    (artifacts / 'saved-mix-native-successor.json').write_text(json.dumps(evidence, indent=2))
    assert parse_qs(urlsplit(music.url).query)['list'] == [remote]
    assert evidence['native_order'] == expected
    assert not evidence['media']['paused']
    current = evidence['player']
    assert current['index'] == 1 and not current['starting'] and not current['paused']
    for field, value in {
            'recordingId': saved['entries'][1]['recording_id'],
            'sourceId': saved['entries'][1]['track_source_id'],
            'occurrenceId': saved['entries'][1]['id'],
            'playlistId': playlist, 'title': 'Song 1',
            'href': f"/track/recording/{saved['entries'][1]['recording_id']}",
    }.items():
        assert current['entry'][field] == value, (field, current)
    retained = page.evaluate("JSON.parse(localStorage.getItem('tuneconsole.playback.queue'))")
    assert [entry['occurrenceId'] for entry in retained['entries']] == [entry['id'] for entry in saved['entries']]
    expect(page.get_by_text('Changes to this playlist also happened on YouTube', exact=True)).to_have_count(0)
    expect(page.get_by_role('button', name='Keep this order')).to_have_count(0)
    expect(page.get_by_role('button', name='Use YouTube changes')).to_have_count(0)
    # Check the ordinary next action against actual audio, independently of
    # the potentially stale occurrence shown by the shared player.
    try:
        page.locator('.hs-next').click()
        h.eventually(lambda: (h.bridge.now_playing or {}).get('video_id') == expected[2],
                     message='Next must continue from native song 2 to song 3', timeout=20)
        page.wait_for_function('''occurrence => {
          const state = window.playbackController.state();
          return state?.entry.occurrenceId === occurrence && !state.starting && !state.paused;
        }''', arg=saved['entries'][2]['id'])
        expect(page.locator('.hs-now-title')).to_have_text('Song 2')
        expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute('data-vid', expected[2])
        expect(page.locator('.pl-actions > .playlist-play')).to_have_attribute('aria-label', 'Pause')
    finally:
        after_next = {
            'expected_video': expected[2], 'bridge': h.bridge.now_playing,
            'player': page.evaluate('window.playbackController.state()'),
            'music_url': music.url, 'dispatches': dispatches,
            'now_playing_title': page.locator('.hs-now-title').inner_text(),
            'highlighted_occurrence': page.locator('#playlist-track-body > tr.now-playing').evaluate_all(
                'rows => rows.map(row => ({video: row.dataset.vid, occurrence: row.dataset.occurrence}))'),
            'media': music.evaluate('''() => ({paused: document.querySelector('video').paused,
              position: document.querySelector('video').currentTime, video_id: fixture.videoId})'''),
        }
        (artifacts / 'saved-mix-after-next.json').write_text(json.dumps(after_next, indent=2))
        page.screenshot(path=artifacts / 'saved-mix-after-next.png', full_page=True)
    assert evidence['highlighted_occurrence'] == [{'video': expected[1], 'occurrence': str(saved['entries'][1]['id'])}]
    assert evidence['now_playing_title'] == 'Song 1'
    assert len(evidence['dispatches']) == 1, (
        'A repaired all-YouTube Mix must keep native successors without another per-song /play', evidence['dispatches'])
    music.close()
    page.close()
