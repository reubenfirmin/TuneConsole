"""Independent rendered actual-library On Air tuning and song selection."""
from contextlib import closing
import json
import socket
import time
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect
import pytest
import uvicorn

from tests.audio_model_support import enable_models
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from tests.test_playlist_mirroring import MirrorClient
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_actual_chill_tuning_and_visible_song_selection(page, monkeypatch):
    report = {'states': []}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    enable_models(monkeypatch)
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        with store.conn.atomic():
            store.conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1')
        # Exercise the ordinary mirrored-playlist handoff with controlled
        # provider replies. A disconnected provider correctly defers /play.
        account = next(account.id for account in store.accounts.get_accounts() if account.is_master)
        provider = MirrorClient()
        report['controlled_transport'] = 'YouTube playlist replies and extension playback acknowledgements'
        app = create_app(store, lambda: {account: provider},
                         now_fn=lambda: report['managed_library']['created_at'], background_work=False)
        bridge, radio = app.state.ctx.bridge, app.state.ctx.radio
        frames = []
        report['requests'] = []
        report['browser_messages'] = []
        observed_paths = ('/radio/', '/playback/', '/bridge/', '/play', '/home/tv/takeover')
        def response_observed(response):
            path = urlsplit(response.url).path
            if path.startswith(observed_paths):
                result = {'url': response.url, 'status': response.status}
                if path == '/play':
                    result['reply'] = response.json()
                report['requests'].append(result)
        page.on('response', response_observed)
        page.on('requestfailed', lambda r: report['requests'].append(
            {'url': r.url, 'failure': r.failure}) if urlsplit(r.url).path.startswith(observed_paths) else None)
        page.on('console', lambda message: report['browser_messages'].append(
            {'type': message.type, 'text': message.text}) if message.type != 'error' or
            'Failed to load resource' not in message.text else None)
        page.on('pageerror', lambda error: report['browser_messages'].append({'pageerror': str(error)}))
        bridge._send = lambda frame: None

        def confirm(frame, *, intent=None):
            frames.append(frame)
            query = parse_qs(urlsplit(frame['url']).query)
            bridge.now_playing = {'video_id': query['v'][0], 'playback_id': frame.get('playbackId'),
                'playlist_ytm_id': query.get('list', [None])[0], 'paused': False,
                'output_ready': True, 'muted': False, 'tab_muted': False}
            bridge.now_playing_seen_at = time.monotonic()
            return True

        monkeypatch.setattr(bridge, 'send_control', confirm)

        async def confirm_control(frame, timeout=5):
            # The simulated extension must acknowledge the outgoing audio pause
            # as well as the new play command. A silent _send cannot confirm it.
            assert frame == {'type': 'pause-for-tv'}, frame
            frames.append(frame)
            return 200, json.dumps({'ok': True, 'paused': True})

        monkeypatch.setattr(bridge, 'request_control', confirm_control)

        def ready(share=None):
            try:
                page.wait_for_function('''share => {
                  const r = Alpine.$data(document.querySelector('.radio-home'));
                  return r.state.position >= 0 && !r.state.updating && !r.tuningBusy && !r.pendingSong &&
                    (share === null || r.state.tuning?.energy === share) &&
                    r.state.directions?.length === 4 && r.state.directions.every(
                      branch => branch.tracks?.length === 6 && !branch.filling);
                }''', arg=share, timeout=90000)
            except Exception:
                report['incomplete_ui'] = page.evaluate('''() => {
                  const r = Alpine.$data(document.querySelector('.radio-home'));
                  return {state: r.state, tuningBusy: r.tuningBusy, pendingSong: r.pendingSong};
                }''')
                report['incomplete_saved_state'] = radio.status()
                report['incomplete_player'] = page.evaluate('window.playbackController.state()')
                report['frames'] = frames
                capture('chill-incomplete-actual')
                raise
            page.evaluate('''() => Promise.all(document.getAnimations().filter(
              a => Number.isFinite(a.effect.getTiming().iterations)
            ).map(a => a.finished.catch(() => {})))''')

        def capture(name):
            page.screenshot(path=report_file(name + '.png'), full_page=True)
            report_file('chill-browser-actual.json').write_text(json.dumps(report, indent=2, default=str) + '\n')

        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1600, 'height': 1100})
                base = f'http://127.0.0.1:{port}'
                opened = time.monotonic()
                response = page.goto(base + '/', timeout=90000)
                report['home_entry'] = {'status': response.status,
                    'read_pending': response.headers.get('x-read-pending')}
                assert response.ok or (response.status == 503 and
                    response.headers.get('x-read-pending') == 'true')
                if not response.ok:
                    capture('chill-home-recovery-actual')
                tab = page.get_by_role('tab', name='On air', exact=True)
                try:
                    # Initial navigation can render the ordinary quiet recovery
                    # shell. Observe its automatic recovery, without reloading.
                    expect(tab).to_be_visible(timeout=90000)
                except Exception:
                    capture('chill-home-incomplete-actual')
                    raise
                report['home_entry']['ready_seconds'] = time.monotonic() - opened
                report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                tab.click()
                expect(tab).to_have_attribute('aria-selected', 'true')
                expect(page.locator('.radio-seed-start').first).to_be_visible(timeout=90000)
                capture('chill-seed-grid-actual')
                index = page.evaluate('''() => Alpine.$data(document.querySelector('.radio-home'))
                  .visibleSeeds.findIndex(song => song.video_id)''')
                assert index >= 0
                page.locator('.radio-seed-start').nth(index).click()
                try:
                    page.wait_for_function('window.playbackController.state()?.paused === false', timeout=30000)
                except Exception:
                    report['incomplete_saved_state'] = radio.status()
                    report['incomplete_player'] = page.evaluate('window.playbackController.state()')
                    report['frames'] = frames
                    capture('chill-start-incomplete-actual')
                    raise
                ready()
                for percent in (10, 50, 85):
                    before = radio.status()
                    current = before['tracks'][before['position']]['key']
                    heard = [track['key'] for track in radio.session.heard]
                    page.get_by_role('button', name='Tune streams', exact=True).click()
                    dialog = page.get_by_role('dialog', name='Tune streams')
                    expect(dialog).to_be_visible()
                    dialog.get_by_role('slider', name='Chill to Full On').fill(str(percent))
                    if percent == 10:
                        capture('chill-tuner-actual')
                    with page.expect_request(lambda r: urlsplit(r.url).path == '/radio/tune') as tuned:
                        dialog.get_by_role('button', name='Apply', exact=True).click()
                    assert tuned.value.post_data_json['energy'] == percent / 100
                    ready(percent / 100)
                    state = radio.status()
                    assert state['tuning']['energy'] == percent / 100
                    assert state['tracks'][state['position']]['key'] == current
                    assert [track['key'] for track in radio.session.heard] == heard
                    observed = {'percent': percent, 'state': state, 'raw_scores': []}
                    for slot in radio.session.directions.slots:
                        for track in slot['tracks']:
                            scores = [dict(r) for r in store.conn.execute('''
                                SELECT v.vibe,v.score,v.source,v.support FROM vibe_recording_fits v
                                JOIN recordings r ON r.id=v.recording_id
                                WHERE r.identity_key=? AND v.vibe IN ('energize','release')''', (track['key'],))]
                            observed['raw_scores'].append({'key': track['key'], 'scores': scores})
                            if percent == 10:
                                assert all(row['score'] <= .6 for row in scores), (track['key'], scores)
                    report['states'].append(observed)
                    capture(f'chill-{percent}-streams-actual')
                    if percent == 10:
                        page.set_viewport_size({'width': 1024, 'height': 900})
                        capture('chill-10-streams-tv-actual')
                        page.set_viewport_size({'width': 1600, 'height': 1100})
                        branch = page.locator('.radio-direction[data-slot="1"]')
                        chosen = state['directions'][1]['tracks'][1]
                        with page.expect_request(lambda r: urlsplit(r.url).path == '/radio/select') as selected:
                            branch.locator('.radio-proposed-art').nth(1).click()
                        assert selected.value.post_data_json['recording_key'] == chosen['key']
                        ready()
                        page.wait_for_function('''key => {
                          const r = Alpine.$data(document.querySelector('.radio-home'));
                          const p = window.playbackController.state();
                          return r.state.tracks?.[r.state.position]?.key === key &&
                            p?.entry?.recordingId === r.state.tracks[r.state.position].recording_id && !p.paused;
                        }''', arg=chosen['key'], timeout=30000)
                        expect(page.locator('.radio-history tr.radio-playing')).to_have_count(1)
                        playing = page.evaluate('window.playbackController.state().entry')
                        saved = store.playlists.device_playlist(radio.session.local_id)
                        occurrence = next(row for row in saved['entries'] if row['id'] == playing['occurrenceId'])
                        assert occurrence['recording_id'] == playing['recordingId']
                        report['selected'] = {'choice': chosen, 'player': playing, 'saved': occurrence,
                                              'state': radio.status()}
                        capture('chill-selected-song-actual')
                report['pending_after'] = store.conn.execute(
                    'SELECT count(*) FROM rec_vibe_pending WHERE position>0').fetchone()[0]
                assert report['pending_after'] > 0
                report['frames'] = frames
                report['provider_mirror'] = {'creations': provider.creations,
                    'playlists': {key: [row['videoId'] for row in value['tracks']]
                                  for key, value in provider.playlists.items()}}
        report_file('chill-browser-actual.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
