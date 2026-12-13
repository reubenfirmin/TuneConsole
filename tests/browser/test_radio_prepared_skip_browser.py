"""Real shared controls and installed extension advance buffered On Air audio."""
import json
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

import pytest

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE, trace_radio_starts
from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient, settle_mirror


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize(('stale_native', 'repeat_skip'), [
    (False, True),
], ids=['second-buffered-next'])
def test_skip_starts_saved_successor_while_further_planning_is_blocked(
        installed_bridge, monkeypatch, stale_native, repeat_skip, pytestconfig):
    h = installed_bridge
    ctx, remote = h.app.state.ctx, MirrorClient()
    radio = ctx.radio
    returning_listener(h.store, 'radio')
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: remote})
    starts = trace_radio_starts(monkeypatch)
    videos = [f'skipVid{i:04d}' for i in range(6)]
    for i, video in enumerate(videos):
        h.store.tracks.upsert_track(video, f'Song {i}', f'Artist {i}',
                                    duration_s=180, available=True)
    rows = {row['video_id']: row for row in h.store.radio_catalog.starter_library_tracks(600)}
    following = tuple(rows[video] for video in videos[1:])
    monkeypatch.setattr(radio.policy, 'next_track', lambda view: next(
        (row for row in following if row['key'] not in {saved['key'] for saved in view.selected}), None))
    started = radio.start(recording_key=rows[videos[0]]['key'])
    assert radio.rotate_recording(started['episode_id'], started['entries'][0]['occurrenceId'])['ok']
    h.eventually(lambda: (
        not radio.session.directions_worker_active
        and len(radio.session.tracks) >= 3
        and 'PL_MIRROR_1' in remote.playlists
        and len(remote.playlists['PL_MIRROR_1']['tracks']) >= 3
    ))
    assert radio.work.start_worker(settle_mirror,
        args=(h.store.youtube, started['local_id'], {h.main: remote})).result(10) == 'confirmed'
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.goto(base + '/#radio')
    music = _music(h, '?playing=true&v=prior')
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    native = NATIVE_QUEUE.replace('__INITIAL_QUEUE__', json.dumps(videos[:3])).replace(
        '__HOLD_REFRESH__', 'false')
    native += '''<script>
      document.querySelector('ytmusic-player-bar .next-button button').onclick = () => {
        fixture.nativeClicks = (fixture.nativeClicks || 0) + 1;
        fixture.nativeNextAt = Date.now();
        fixture.advanceNative(); void document.querySelector('video').play();
      };
      document.querySelector('video').addEventListener('timeupdate', () => {
        const video = document.querySelector('video');
        if (fixture.videoId === fixture.nativeIds[1] && !video.paused && video.readyState >= 2 &&
            video.currentTime > .05 && !fixture.successorAudioAt) fixture.successorAudioAt = Date.now();
      });
    </script>'''
    music.route('https://music.youtube.com/watch?*', lambda route: route.fulfill(
        content_type='text/html', body=primary + native))
    music.route('https://music.youtube.com/fixture-playlist', lambda route: route.fulfill(json=[
        item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']]))
    dispatches = []
    page.on('request', lambda request: dispatches.append(request.post_data_json)
            if urlsplit(request.url).path == '/play' else None)
    page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
    music.wait_for_url(f'**/watch?v={videos[0]}&list=PL_MIRROR_1&index=0&tcPlayback=*', timeout=20000)
    music.wait_for_function('window.fixture && window.__tcNowPoller')
    _sample(h, music)
    page.wait_for_function('window.playbackController.state()?.paused === false')
    h.eventually(lambda: radio.session.position == 0 and radio.session.monitoring)
    h.eventually(lambda: not radio.session.directions_worker_active)
    artifacts = Path(pytestconfig.getoption('--output'))
    artifacts.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=artifacts / f'prepared-before-{stale_native}.png', full_page=True)
    if stale_native:
        music.evaluate("ids => { fixture.nativeIds = ids; fixture.holdRefresh = true }",
                       [videos[0], 'wrong-next0', videos[2]])
    retained_token = h.bridge.now_playing['playback_id']
    skip_frames = []
    send = h.bridge._send

    async def sent(frame):
        if frame.get('type') == 'next':
            skip_frames.append(dict(frame))
        await send(frame)

    monkeypatch.setattr(h.bridge, '_send', sent)
    entered, release = Event(), Event()
    fill = radio.queue.fill_forward

    def blocked_fill(session, position):
        entered.set()
        if not release.wait(30):
            raise TimeoutError('Test did not release background planning')
        return fill(session, position)

    monkeypatch.setattr(radio.queue, 'fill_forward', blocked_fill)
    radio.queue.prepare(radio.session)
    assert entered.wait(10)
    try:
        button = page.get_by_role('button', name='Next / skip', exact=True)
        button.evaluate("button => button.addEventListener('click', () => { window.__skipClickedAt = Date.now(); }, "
                        "{capture: true, once: true})")
        button.click()
        clicked_at = page.evaluate('window.__skipClickedAt')
        music.wait_for_function("id => fixture.videoId === id && fixture.successorAudioAt", arg=videos[1], timeout=15000)
        audio_at = music.evaluate('fixture.successorAudioAt')
        _sample(h, music)
        page.wait_for_function("id => window.playbackController.state()?.entry.videoId === id && "
                               "!window.playbackController.state().paused", arg=videos[1], timeout=15000)
        assert not release.is_set(), 'Audio must start before further planning is released'
        page.screenshot(path=artifacts / f'prepared-after-{stale_native}.png', full_page=True)
        assert len(dispatches) == 1
        assert len(skip_frames) == 1 and 'id' not in skip_frames[0]
        assert skip_frames[0]['videoId'] == videos[0]
        assert skip_frames[0]['playlist'] == 'PL_MIRROR_1' and skip_frames[0]['queueIndex'] == 0
        assert h.bridge.now_playing['playback_id'] == retained_token
        if not stale_native:
            assert music.evaluate('fixture.nativeClicks') == 1
            assert h.bridge.now_playing['playback_id'] == retained_token
        artifacts = Path(pytestconfig.getoption('--output'))
        artifacts.mkdir(parents=True, exist_ok=True)
        (artifacts / f'prepared-skip-{stale_native}.json').write_text(json.dumps({
            'click_to_successor_audio_ms': audio_at - clicked_at,
            'planning_still_blocked': True, 'play_dispatches': len(dispatches),
            'stale_native': stale_native,
            'click_to_native_next_ms': music.evaluate('fixture.nativeNextAt || null') - clicked_at
                if not stale_native else None,
        }, indent=2))
        if repeat_skip:
            # The first playing report can still be waiting behind the held
            # planner. A second already saved successor must remain usable.
            saved_before_second = h.store.playlists.device_playlist(started['local_id'])
            assert [row['recording_id'] for row in saved_before_second['entries'][:3]] == [
                rows[video]['recording_id'] for video in videos[:3]]
            writing, finish_write = Event(), Event()
            # Stall this one capture before it locks the inbox. The worker
            # can still finish earlier history while the API reads ahead.
            inbox = h.store.playback_feedback.queue
            capture = inbox.capture_record

            def hold_second_skip(kind, identity, body, now):
                if body.get('kind') == 'next' and body.get('videoId') == videos[1]:
                    writing.set()
                    if not finish_write.wait(20):
                        raise TimeoutError('Test did not release skip history write')
                return capture(kind, identity, body, now)

            monkeypatch.setattr(inbox, 'capture_record', hold_second_skip)
            try:
                button.click()
                music.wait_for_function("id => fixture.videoId === id && "
                    "!document.querySelector('video').paused && "
                    "document.querySelector('video').readyState >= 2 && "
                    "document.querySelector('video').currentTime > .05", arg=videos[2], timeout=5000)
                _sample(h, music)
                assert writing.wait(5), 'Second skip never reached history'
                page.wait_for_function('''expected => {
                    const state = window.playbackController.state();
                    return state?.entry.videoId === expected.primary_video_id && !state.paused && state.index === 2 &&
                        state.entry.occurrenceId === expected.id && state.entry.recordingId === expected.recording_id;
                }''', arg=saved_before_second['entries'][2], timeout=5000)
                assert music.evaluate('fixture.nativeClicks') == 2 and len(dispatches) == 1
                assert len(skip_frames) == 2 and all('id' not in frame for frame in skip_frames)
                assert h.bridge.now_playing['playback_id'] == retained_token
                assert h.bridge.now_playing['video_id'] == videos[2]
                h.eventually(lambda: radio.session.position == 2, timeout=5)
                assert h.store.playlists.device_playlist(started['local_id'])['entries'] == saved_before_second['entries']
                assert not release.is_set()
            finally:
                finish_write.set()
                (artifacts / 'second-prepared-skip.json').write_text(json.dumps({
                    'player': page.evaluate('window.playbackController.state()'),
                    'native': music.evaluate('({video: fixture.videoId, clicks: fixture.nativeClicks})'),
                    'bridge': h.bridge.now_playing, 'starts': starts,
                    'plays': [event['video_id'] for event in h.store.history.play_events_since(0)],
                    'saved': saved_before_second['entries'],
                    'session_position': radio.session.position,
                    'second_skip_write_held': writing.is_set(),
                    'planning_still_blocked': not release.is_set(),
                }, indent=2))
    finally:
        release.set()
    expected_position = 2 if repeat_skip else 1
    h.eventually(lambda: radio.session.position == expected_position)
    h.eventually(lambda: not radio.session.directions_worker_active and
                 len(h.store.playlists.device_playlist(started['local_id'])['entries']) == expected_position + 3)
    saved = h.store.playlists.device_playlist(started['local_id'])
    assert len(saved['entries']) == expected_position + 3
    assert radio.session.heard[-1]['key'] == rows[videos[expected_position]]['key']
    assert len({row['id'] for row in saved['entries']}) == expected_position + 3
    h.eventually(lambda: len(h.store.player_events.player_events_since(0, kind='next')) == expected_position,
                 message=lambda: {
                     'saved_skips': h.store.player_events.player_events_since(0, kind='next'),
                     'pending_skips': [row['body']['videoId'] for row in h.store.playback_feedback.observations()
                                       if row['body'].get('kind') == 'next'],
                 })
    skips = h.store.player_events.player_events_since(0, kind='next')
    assert [event['video_id'] for event in skips] == videos[:expected_position]
    # Listening attribution names the validated playlist (provider ID once
    # mirrored, otherwise its app scope) so play_events and player_events agree.
    playlist = h.store.playlists.get_playlist(started['local_id'])
    attributed_playlist = playlist.provider_playlist_id or playlist.playlist_scope_id
    assert all(event['account_id'] == h.main and event['playlist_ytm_id'] == attributed_playlist for event in skips)
