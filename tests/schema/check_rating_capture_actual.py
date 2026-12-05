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
        candidates = store.conn.execute('''
            SELECT p.id playlist_id,t.video_id,t.recording_id,t.title,t.artist
            FROM active_playlists p JOIN playlist_tracks pt ON pt.playlist_id=p.id
            JOIN catalog_tracks t ON t.id=pt.track_id
            WHERE p.account_id=? AND p.provider_playlist_id<>'LM' AND t.video_id IS NOT NULL
            ORDER BY (lower(t.title) LIKE '%star shpongled banner%') DESC,p.id,pt.position
            LIMIT 1000''', (account.id,)).fetchall()
        selected = next(dict(row) for row in candidates
            if store.tracks.repository.recording_other_rating_status(row['recording_id'], account.id) == 'INDIFFERENT')
        recording, video = selected['recording_id'], selected['video_id']
        initial = store.tracks.recording_rating_status(recording)
        desired = 'INDIFFERENT' if initial == 'LIKE' else 'LIKE'
        remote = FakeClient()
        app = create_app(store, lambda: {account.id: remote}, background_work=False)
        entered, release = threading.Event(), threading.Event()

        def calculate():
            assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
            entered.set()
            assert release.wait(90)

        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            base = f'http://127.0.0.1:{listener.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
            with LiveServer(server, sockets=[listener]):
                worker = app.state.ctx.work.start_worker(calculate)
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
                    assert response.json() == {'ok': True}
                    pending[0].abort('failed')
                    eventually(lambda: store.tracks.repository.recording_rating_status(recording) == desired)
                    assert not worker.done()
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
                    release.set()
                worker.result(5)
                eventually(lambda: not list(store.choice_capture.file.rows(kind='recording_rating')))
                evidence['provider_writes'] = remote.rated
        report_file(f'2161-rating-{width}.json').write_text(json.dumps(evidence, indent=2))
