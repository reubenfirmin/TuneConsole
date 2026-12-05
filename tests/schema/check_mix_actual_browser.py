"""Check a rendered Mix Tape launch with a private actual-library snapshot."""

import socket
import time
import json
from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import FakeClient, _track
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.util.version_policy import VersionSelection
from yt_playlist.web.app import create_app


@pytest.mark.browser
@pytest.mark.parametrize('previous_radio', [None, 'paused', 'paused-renamed'])
def test_actual_library_mix_hands_off_to_player(page, monkeypatch, previous_radio):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
            # This private replay starts a new session. A captured stopped
            # checkpoint may point to a playlist deleted after capture.
            store.conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1')
        # Complete ordinary bounded grooming so the UI check cannot pass before
        # the named version links exist. This limit bounds review work only.
        grooming_started = time.monotonic()
        while catalog_grooming._state(store.conn).get('next_at', 0) <= 10**12:
            assert time.monotonic() - grooming_started < 180, 'Review grooming sweep remains incomplete'
            store.tracks.groom_catalog_batch(10**12)
        policy = store.tracks.version_policy()
        named_keys = dict(store.conn.execute(
            'SELECT id,identity_key FROM recordings WHERE id IN (558,6783,3891,6678)'))
        for first, second in ((558, 6783), (3891, 6678)):
            assert set(policy['confirmed_memberships'][named_keys[first]]) & set(
                policy['confirmed_memberships'][named_keys[second]])
        account = store.accounts.get_master_account().id
        provider = FakeClient()
        app = create_app(store, lambda: {account: provider}, background_work=False)
        bridge = app.state.ctx.bridge
        frames = []
        bridge._send = lambda frame: None

        def confirm_current_track(frame, *, intent=None):
            frames.append(frame)
            query = parse_qs(urlsplit(frame['url']).query)
            remote = query.get('list', [None])[0]
            bridge.now_playing = {
                'video_id': query['v'][0],
                'playback_id': frame.get('playbackId'),
                'playlist_ytm_id': remote,
                'paused': False,
                'output_ready': True,
                'muted': False,
                'tab_muted': False,
            }
            bridge.now_playing_seen_at = time.monotonic()
            return True

        async def control(frame, *, timeout):
            assert frame['type'] in ('pause-for-tv', 'playpause')
            paused = frame.get('action') != 'play'
            bridge.now_playing = {**(bridge.now_playing or {}), 'paused': paused}
            bridge.now_playing_seen_at = time.monotonic()
            return 200, json.dumps({'ok': True, 'paused': paused, 'videoId': frame.get('videoId')})

        monkeypatch.setattr(bridge, 'send_control', confirm_current_track)
        monkeypatch.setattr(bridge, 'request_control', control)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 900})
                base = f'http://127.0.0.1:{port}'
                if previous_radio:
                    page.goto(base + '/?panel=radio', timeout=90000)
                    expect(page.locator('.radio-seed-start').first).to_be_visible(timeout=30000)
                    index = page.evaluate('''() => Alpine.$data(document.querySelector('.radio-home'))
                      .visibleSeeds.findIndex(song => song.video_id)''')
                    assert index >= 0
                    with page.expect_response(lambda reply: reply.url.endswith('/radio/start')) as started:
                        page.locator('.radio-seed-start').nth(index).click()
                    assert started.value.status == 200 and started.value.json()['ok']
                    page.wait_for_function('window.playbackController.state()?.paused === false')
                    page.wait_for_function('''() => {
                      const radio = Alpine.$data(document.querySelector('.radio-home'));
                      return radio.state.directions?.length === 4 &&
                        radio.state.directions.every(branch => branch.tracks?.length);
                    }''', timeout=30000)
                    page.evaluate("window.playbackController.command('pause')")
                    page.wait_for_function('window.playbackController.state()?.paused === true')
                    if previous_radio == 'paused-renamed':
                        recording = started.value.json()['entries'][0]['recordingId']
                        store.conn.execute('UPDATE recordings SET identity_key=? WHERE id=?',
                                           ('corrected radio title|corrected artist', recording))
                        store.conn.commit()
                response = page.goto(base + '/', timeout=90000)
                assert response.ok
                mix_tab = page.get_by_role('tab', name='Mix tapes', exact=True)
                expect(mix_tab).to_be_visible(timeout=30000)
                mix_tab.click()
                expect(mix_tab).to_have_attribute('aria-selected', 'true', timeout=90000)
                cards = page.locator('.gen-card:has(.gen-play)')
                expect(cards.first).to_be_visible(timeout=90000)
                rendered_cards = []
                for index in range(cards.count()):
                    rendered_tracks = cards.nth(index).locator('[data-tracks]').evaluate(
                        'card => JSON.parse(card.dataset.tracks)')
                    rendered_selection = VersionSelection(policy)
                    assert all(rendered_selection.take(track['key']) for track in rendered_tracks), \
                        'A rendered Mix Tape repeated a confirmed song group'
                    rendered_cards.append(rendered_tracks)
                assert any(policy['confirmed_memberships'].get(track['key'])
                           for tracks in rendered_cards for track in tracks), \
                    'Rendered cards must exercise a song with a confirmed version relationship'
                # Wait for the actual entrance motion before judging the page.
                # Infinite decorative animations keep running normally.
                page.evaluate('''() => Promise.all(document.getAnimations().filter(
                  animation => Number.isFinite(animation.effect.getTiming().iterations)
                ).map(animation => animation.finished.catch(() => {})))''')
                image_states = cards.locator('img').evaluate_all('''images => images.map(image => ({
                  source: image.currentSrc || image.src, complete: image.complete,
                  width: image.naturalWidth, height: image.naturalHeight
                }))''')
                report_file('groomed-mix-rendered-cards.json').write_text(json.dumps({
                    'named_keys': named_keys, 'cards': rendered_cards, 'images': image_states,
                }, indent=2))
                page.screenshot(path=report_file('groomed-mix-cards-actual.png'), full_page=True)
                card = next((cards.nth(i) for i, tracks in enumerate(rendered_cards)
                             if all(track.get('video_id') for track in tracks)
                             and any(policy['confirmed_memberships'].get(track['key'])
                                     for track in tracks)), None)
                assert card is not None, 'No YouTube Mix Tape exercises a confirmed song group'
                card.locator('.gen-poster').hover()
                page.evaluate('''() => Promise.all(document.getAnimations().filter(
                  animation => Number.isFinite(animation.effect.getTiming().iterations)
                ).map(animation => animation.finished.catch(() => {})))''')
                page.screenshot(path=report_file('groomed-mix-card-hover-actual.png'), full_page=True)
                selected = card.locator('[data-tracks]').evaluate(
                    'card => JSON.parse(card.dataset.tracks).map(track => track.video_id)')
                assert len(selected) == len(set(selected)), 'Mix Tape repeated the same YouTube recording'
                recording_ids = card.locator('[data-tracks]').evaluate(
                    'card => JSON.parse(card.dataset.tracks).map(track => track.recording_id)')
                assert len(recording_ids) == len(set(recording_ids)), 'Mix Tape repeated the same catalog recording'
                version_selection = VersionSelection(store.tracks.version_policy())
                selected_keys = [row[0] for video in selected for row in store.conn.execute('''
                    SELECT r.identity_key FROM track_sources s JOIN recordings r ON r.id=s.recording_id
                    WHERE s.video_id=?
                ''', (video,))]
                assert all(version_selection.take(key) for key in selected_keys), \
                    'Mix Tape repeated a confirmed song group'
                for video in selected:
                    provider._catalog[video] = _track(video, video, 'Artist', set_video_id='set-' + video)
                with page.expect_response(lambda reply: reply.url.endswith('/home/generate'), timeout=90000) as saved:
                    card.locator('.gen-play').click()
                launch = saved.value
                print('MIX_LAUNCH_STATUS=' + str(launch.status))
                print('MIX_LAUNCH_RESPONSE=' + launch.text()[:1000])
                assert launch.status == 200
                assert launch.headers.get('x-mix-playback') == '1'
                result = launch.json()
                remote = provider.created[0][0]
                assert len(selected) > 1
                assert [track['videoId'] for track in provider._tracks[remote]] == selected
                assert result['playback_url'] == f'https://music.youtube.com/watch?v={selected[0]}&list={remote}'
                local = store.playlists.get_playlist_for_account(account, remote)
                assert [row[1] for row in store.playlists.get_playlist_tracks_with_meta(local.id)] == selected
                page.wait_for_function('''expected => {
                  const state = window.playbackController.nativeStatus();
                  return state?.now_playing?.playlist_ytm_id === expected && !state.now_playing.paused;
                }''', arg=remote, timeout=15000)
                page.wait_for_url(f"http://127.0.0.1:{port}{result['playlist_url']}")
                expect(page.locator('#playlist-track-body > tr')).to_have_count(len(selected))
                expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute(
                    'data-vid', selected[0])
                bridge.now_playing = {**bridge.now_playing, 'video_id': provider._tracks[remote][1]['videoId']}
                bridge.now_playing_seen_at = time.monotonic()
                page.evaluate('window.playbackStatus.refresh()')
                expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute('data-vid', selected[1])
                expect(page.locator('.gen-done, .mix-launch-view')).to_have_count(0)
                page.screenshot(path=report_file('restored-mix-playlist-actual.png'))
                assert len(frames) == (2 if previous_radio else 1)
                if previous_radio:
                    assert not app.state.ctx.radio.status()['active']
                    page.goto(base + '/?panel=radio', timeout=90000)
                    expect(page.locator('.radio-seed-start')).to_have_count(16, timeout=30000)
                    expect(page.locator('.radio-session')).to_be_hidden()
                    with page.expect_response(lambda reply: reply.url.endswith('/radio/start')) as restarted:
                        page.locator('.radio-seed-start').nth(2).click()
                    assert restarted.value.status == 200 and restarted.value.json()['ok']
                    page.wait_for_function('''() => {
                      const state = window.playbackController.state();
                      return state?.entry.radio && !state.paused && !state.starting;
                    }''', timeout=15000)
                    page.wait_for_function('''() => {
                      const radio = Alpine.$data(document.querySelector('.radio-home'));
                      return radio.state.directions?.length === 4 &&
                        radio.state.directions.every(branch => branch.tracks?.length);
                    }''', timeout=30000)
                    page.screenshot(path=report_file('radio-after-paused-handoff-actual.png'))
