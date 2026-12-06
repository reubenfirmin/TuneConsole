"""Actual playlist hearts remain usable while a worker calculation is blocked."""
from contextlib import closing
import json
import socket
import threading
import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from tests.test_rating_capture import eventually
from yt_playlist.core.store import Store
from yt_playlist.repos.rating_queries import RATING_CTE
from yt_playlist.web.app import create_app


@pytest.mark.browser
@pytest.mark.parametrize('width', [1600, 1920])
def test_actual_playlist_heart_during_worker_read(page, monkeypatch, width):
    evidence = {'provider': 'Controlled client; no audio or live-library writes'}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    with closing((store := Store(path)).conn):
        store.init_schema()
        account = store.accounts.get_master_account()
        selected = dict(store.conn.execute(f'''WITH {RATING_CTE}
            SELECT p.id playlist_id,t.video_id,t.recording_id,t.title,t.artist
            FROM active_playlists p JOIN playlist_tracks pt ON pt.playlist_id=p.id
            JOIN catalog_tracks t ON t.id=pt.track_id
            LEFT JOIN recording_ratings rr ON rr.recording_id=t.recording_id
            WHERE p.account_id=? AND p.provider_playlist_id<>'LM' AND t.video_id IS NOT NULL
              AND COALESCE(rr.status,'INDIFFERENT')='INDIFFERENT'
            ORDER BY (lower(t.title) LIKE '%star shpongled banner%') DESC,p.id,pt.position
            LIMIT 1''', (account.id,)).fetchone())
        recording, video = selected['recording_id'], selected['video_id']
        initial = store.tracks.recording_rating_status(recording)
        desired = 'INDIFFERENT' if initial == 'LIKE' else 'LIKE'
        evidence.update(selected=selected, initial=initial, desired=desired)
        remote = FakeClient()
        entered, release = threading.Event(), threading.Event()
        store.playback_feedback.capture('live', account.id, {'videoId': video,
            'metadataVerified': False, 'videoVerified': True}, time.time() - 2)
        for index in range(798):
            store.playback_feedback.capture('player', account.id, {'kind': 'tick',
                'videoId': video, 'position': 15, 'duration': 180}, time.time() - 1 + index / 10000)
        captured = list(store.choice_capture.file.rows())
        evidence['initial_pending'] = len(captured)
        def calculate():
            assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
            entered.set()
            assert release.wait(90)

        app = create_app(store, lambda: {account.id: remote}, background_work=False)
        calculations = []
        identify = app.state.local_music.schedule_identification

        def schedule_identification():
            # Admit the controlled read before the real startup identification
            # job, whose duration depends on the imported library's files.
            if not calculations:
                calculations.append(app.state.ctx.work.start_worker(calculate))
            identify()

        monkeypatch.setattr(app.state.local_music, 'schedule_identification', schedule_identification)

        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            base = f'http://127.0.0.1:{listener.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
            with LiveServer(server, sockets=[listener]):
                calculation, = calculations
                errors, pending = [], []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.set_viewport_size({'width': width, 'height': 1080})
                try:
                    assert entered.wait(5)
                    page.goto(f'{base}/playlist/{selected["playlist_id"]}')
                    row = page.locator(f'tr.srow[data-vid="{video}"]')
                    heart = row.locator('.like-btn')
                    expect(heart).to_be_visible()
                    expect(heart).to_have_attribute('aria-pressed', str(initial == 'LIKE').lower())

                    def hold(route):
                        if route.request.method == 'POST':
                            pending.append(route)
                        else:
                            route.continue_()

                    page.route(f'**/track/recording/{recording}/rating', hold)
                    began = time.monotonic()
                    with page.expect_request(lambda request: request.method == 'POST' and request.url.endswith('/rating')):
                        heart.click()
                    expect(heart).to_have_attribute('aria-pressed', str(desired == 'LIKE').lower())
                    assert len(pending) == 1
                    assert store.tracks.repository.recording_rating_status(recording) == initial
                    response = pending[0].fetch()
                    evidence['capture_response'] = {
                        'status': response.status,
                        'body': response.text(),
                        'seconds': time.monotonic() - began,
                    }
                    assert response.json() == {'ok': True, 'recording_id': recording, 'status': desired}
                    pending[0].abort('failed')
                    eventually(lambda: store.tracks.repository.recording_rating_status(recording) == desired)
                    evidence['sql_seconds'] = time.monotonic() - began
                    assert not release.is_set()
                    assert not calculation.done()
                    assert any(row['kind'] == 'recording_rating' and row.get('frontend_applied')
                               and row['body']['data']['recording_id'] == recording
                               for row in store.choice_capture.file.rows())
                    assert page.request.get(f'{base}/track/recording/{recording}/rating').json()['status'] == desired
                    expect(row).not_to_contain_text('Rating not confirmed')
                    expect(row.locator('[role=status], [role=alert]')).to_have_count(0)
                    expect(heart).to_be_enabled()
                    page.reload()
                    expect(heart).to_have_attribute('aria-pressed', str(desired == 'LIKE').lower())
                    page.wait_for_function("JSON.parse(localStorage.getItem('tuneconsole-rating-captures')).length === 0")
                    assert len(pending) == 1, 'Lost capture replies reconcile before retrying'
                    page.evaluate('''() => Promise.all(document.getAnimations().filter(
                        animation => Number.isFinite(animation.effect.getTiming().iterations)
                    ).map(animation => animation.finished.catch(() => {})))''')
                    row.evaluate("element => element.scrollIntoView({block: 'center', behavior: 'instant'})")
                    expect(heart).to_be_visible()
                    page.screenshot(path=report_file(f'2161-playlist-{width}.png'))
                    row.screenshot(path=report_file(f'2161-heart-{width}.png'))
                    evidence.update(selected=selected, initial=initial, desired=desired,
                        sql_while_read_blocked=True, elapsed=time.monotonic() - began,
                        asset_version=page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                        page_errors=errors)
                    assert not errors
                finally:
                    retained = list(store.choice_capture.file.rows())
                    evidence['frontend_applied_before_release'] = sum(bool(row.get('frontend_applied')) for row in retained)
                    evidence['frontend_sequence_before_release'] = store.playback_feedback.queue.frontend_sequence
                    evidence['sql_before_release'] = store.tracks.repository.recording_rating_status(recording)
                    report_file(f'2161-rating-{width}.json').write_text(json.dumps(evidence, indent=2))
                    release.set()
                calculation.result(10)
                evidence['provider_writes'] = remote.rated
                evidence['remaining_worker_jobs'] = store.playback_feedback.pending()
        report_file(f'2161-rating-{width}.json').write_text(json.dumps(evidence, indent=2))
