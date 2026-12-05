"""Independent acceptance from playlist discovery to a named Library rating."""
from contextlib import closing
import json
from socket import socket
from threading import Event
from time import monotonic

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import FakeClient
from tests.home_fixture_support import returning_listener
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from tests.test_rating_capture import eventually
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_reported_song_heart_from_ordinary_playlist_navigation(page, monkeypatch, caplog):
    report = {'limits': 'Private actual library; controlled remote rating; no playback'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck.is_dev_install', lambda: True)
    with closing((store := Store.open_current(path)).conn):
        returning_listener(store, 'vibes', now=report['managed_library']['created_at'] + 1)
        report['controlled_setup'] = 'Completed setup and prior Vibe use in the private app'
        account = store.accounts.get_master_account().id
        named = store.tracks.recording_detail(4965)
        assert named and 'Star Shpongled Banner' in named['title'], named
        recording = named['recording_id']
        selected = store.conn.execute('''
            SELECT p.id,p.title,t.video_id,t.recording_id,t.title song,t.artist
            FROM active_playlists p JOIN playlist_tracks pt ON pt.playlist_id=p.id
            JOIN catalog_tracks t ON t.id=pt.track_id
            WHERE p.account_id=? AND t.recording_id=?
              AND p.provider_playlist_id<>'LM' AND t.video_id IS NOT NULL
            ORDER BY p.id LIMIT 1''', (account, recording)).fetchone()
        assert selected, 'The reported recording needs an ordinary saved playlist'
        selected = dict(selected)
        report['selected'] = selected
        report['other_account_status'] = store.tracks.repository.recording_other_rating_status(recording, account)
        assert report['other_account_status'] == 'INDIFFERENT'
        initial = store.tracks.recording_rating_status(recording)
        desired = 'INDIFFERENT' if initial == 'LIKE' else 'LIKE'
        report.update(initial=initial, desired=desired)
        remote = FakeClient()
        app = create_app(store, lambda: {account: remote}, background_work=False)
        entered, release = Event(), Event()

        def queue_snapshot():
            rows = list(store.choice_capture.file.rows())
            return {'count': len(rows), 'first_rows': rows[:8],
                    'ratings': [row for row in rows if row['kind'] == 'recording_rating']}

        report['queue_before_start'] = queue_snapshot()

        def held_reader():
            assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
            entered.set()
            assert release.wait(90)

        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            base = f'http://127.0.0.1:{sock.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                errors, held = [], []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.set_viewport_size({'width': 1600, 'height': 1080})
                page.goto(base + '/', timeout=90000)
                navigation = page.get_by_role('link', name='Playlists', exact=True)
                expect(navigation).to_be_visible()
                navigation.click()
                expect(page).to_have_url(base + '/playlists', timeout=30000)
                expect(page.get_by_role('heading', name='Playlists', exact=True)).to_be_visible(timeout=30000)
                link = page.locator(f'a.ptitle[href="/playlist/{selected["id"]}"]').first
                if not link.is_visible():
                    page.locator('.playlist-shortcut').filter(has_text='Generated').click()
                expect(link).to_be_visible(timeout=30000)
                page.screenshot(path=report_file('rating-review-playlist-discovery.png'))
                link.click()
                row = page.locator(f'tr.srow[data-vid="{selected["video_id"]}"]').first
                heart = row.locator('.like-btn')
                row.scroll_into_view_if_needed()
                expect(heart).to_be_visible()
                expect(heart).to_have_attribute('aria-pressed', str(initial == 'LIKE').lower())
                page.screenshot(path=report_file('rating-review-before.png'))
                worker = app.state.ctx.work.start_worker(held_reader)
                url = f'/track/recording/{recording}/rating'

                def hold(route):
                    if route.request.method == 'POST':
                        held.append(route)
                    else:
                        route.continue_()

                page.route('**' + url, hold)
                try:
                    assert entered.wait(5)
                    heart.click()
                    expect(heart).to_have_attribute('aria-pressed', str(desired == 'LIKE').lower())
                    page.wait_for_function("JSON.parse(localStorage.getItem('tuneconsole-rating-captures')).length === 1")
                    report['frontend_journal'] = page.evaluate("JSON.parse(localStorage.getItem('tuneconsole-rating-captures'))")
                    assert report['frontend_journal'][0]['recordingId'] == recording
                    assert report['frontend_journal'][0]['likeStatus'] == desired
                    assert store.tracks.repository.recording_rating_status(recording) == initial
                    expect(row.locator('[role=alert], [role=status]')).to_have_count(0)
                    expect(row).not_to_contain_text('Rating not confirmed')
                    page.screenshot(path=report_file('rating-review-response-held.png'))
                    assert len(held) == 1
                    report['queue_before_rating_post'] = queue_snapshot()
                    started = monotonic()
                    response = held[0].fetch()
                    assert response.status == 200 and response.json() == {'ok': True}
                    report['capture_seconds'] = monotonic() - started
                    report['queue_after_capture'] = queue_snapshot()
                    report['backend_after_capture'] = page.request.get(base + url).json()
                    # Lose a successful reply; a later fresh read must reconcile
                    # the captured action without posting the mutation again.
                    held[0].abort('failed')
                    eventually(lambda: store.tracks.repository.recording_rating_status(recording) == desired,
                               timeout=30)
                    report['sql_publish_seconds'] = monotonic() - started
                    assert not worker.done()
                    report['shared_backend'] = page.request.get(base + url).json()
                    assert report['shared_backend']['status'] == desired
                    report['source_statuses'] = store.tracks.recording_rating_statuses(recording, account)
                    report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                    page.reload()
                    expect(heart).to_have_attribute('aria-pressed', str(desired == 'LIKE').lower())
                    page.wait_for_function("JSON.parse(localStorage.getItem('tuneconsole-rating-captures')).length === 0")
                    assert len(held) == 1
                    for width in (1600, 1920):
                        page.set_viewport_size({'width': width, 'height': 1080})
                        row.evaluate("element => element.scrollIntoView({block:'center',behavior:'instant'})")
                        page.screenshot(path=report_file(f'rating-review-after-{width}.png'))
                    row.locator('.ptitle').click()
                    expect(page.get_by_role('heading', name=named['title'], exact=True).first).to_be_visible()
                    detail_heart = page.locator('.track-heart')
                    expect(detail_heart).to_have_attribute('aria-pressed', str(desired == 'LIKE').lower())
                    page.screenshot(path=report_file('rating-review-detail.png'))
                    report['detail_destination'] = page.url
                    assert not errors, errors
                    report['page_errors'] = errors
                finally:
                    report['final_sql_status'] = store.tracks.repository.recording_rating_status(recording)
                    report['queue_before_reader_release'] = queue_snapshot()
                    report['application_warnings'] = caplog.text[-30000:]
                    report_file('rating-review.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
                    release.set()
                worker.result(10)
                eventually(lambda: not list(store.choice_capture.file.rows(kind='recording_rating')))
                report['provider_writes'] = remote.rated
        report_file('rating-review.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
