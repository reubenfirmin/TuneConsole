"""Independent audit observations through a real recurring publisher and HTTP."""
from html import unescape
import re
from threading import Event
import time
from urllib.request import urlopen

import pytest
from fastapi.testclient import TestClient

from yt_playlist.core import updatecheck
from yt_playlist.core.playback_feedback import drain
from yt_playlist.core.worker_coordinator import BACKGROUND
from yt_playlist.rec import choice_evidence
from yt_playlist.web.app import create_app


def attributes(markup):
    return dict(re.findall(r'([\w-]+)="([^"]*)"', markup))


def test_http_feedback_and_real_periodic_publication_reach_hourly_audit(
        file_backed_store, tmp_path, monkeypatch, record_property):
    store = file_backed_store
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    store.accounts.upsert_account('Main', None, True)
    choice_evidence.issue(store, 'albums', [{'id': 'review-album'}], time.time() - 1,
                          context={}, opportunity_id='review-album')
    while store.playback_feedback.pending():
        assert drain(store)
    app = create_app(store, lambda: {}, background_work=False)
    work, worker, finished = app.state.ctx.work, app.state.ctx.rec_worker, Event()
    worker.enabled = True
    periodic = worker._periodic

    def selected_periodic(name, callback, interval, delay):
        if name == 'album feedback':
            def run():
                result = callback()
                work.coordinator.cancel('rec: ' + name)
                finished.set()
                return result
            periodic(name, run, interval, delay)

    monkeypatch.setattr(worker, '_periodic', selected_periodic)
    snapshots, timings = [], work.executions.timings

    def observed_timings():
        value = timings()
        snapshots.append(value)
        return value

    monkeypatch.setattr(work.executions, 'timings', observed_timings)
    with TestClient(app, base_url='http://localhost') as http:
        assert http.post('/album/feedback', data={
            'browse_id': 'review-album', 'kind': 'more',
            'opportunity_id': 'review-album'}).status_code == 204
        worker.start_ticker()
        assert finished.wait(10)
        work.coordinator.call(lambda: None, priority=BACKGROUND)
        assert not store.album_feedback.pending_responses(after=0, limit=128)
        response, = store.rec_ledger.evidence().records('response')
        assert (response['option_id'], response['details']) == ('review-album', {'kind': 'more'})
        page = http.get('/worker-audit')
        assert page.status_code == 200
        assert len(snapshots) == 1
        now, observations = snapshots[0]
        phases = [phase for row in observations for phase in row['phases']
                  if phase['job'] == 'album_feedback']
        elapsed = {kind: sum(max(0., min(now, phase['finished_at']) -
                        max(now - 3600, phase['started_at']))
                        for phase in phases if phase['phase'] == kind)
                   for kind in ('read', 'finalize')}
        assert elapsed['read'] > 0 and elapsed['finalize'] > 0
        maximum = max(phase['call_duration'] for phase in phases if phase['phase'] == 'finalize')
        row = re.search(r'<tr\b[^>]*data-worker-job="album_feedback".*?</tr>', page.text, re.S).group()
        fields = attributes(row)
        expected = 100 * elapsed['finalize'] / sum(elapsed.values())
        assert float(fields['data-finalize']) == pytest.approx(expected)
        assert float(fields['data-maxfinalize']) == pytest.approx(maximum)
        assert 'Completed: 1 processed' in unescape(row)
        records = work.executions.records()
        assert any(item['job'] == 'album_feedback' and item['status'] == 'completed' for item in records)
        retained = work.executions.ledger.records(timings=True)
        assert any(phase['job'] == 'album_feedback' and phase['phase'] == 'finalize'
                   for item in retained for phase in item['phases'])
        record_property('entry_point', 'POST /album/feedback -> RecWorker.start_ticker -> real periodic publication -> GET /worker-audit')
        record_property('saved_response', response)
        record_property('observed_phases', phases)
        record_property('independent_elapsed', elapsed)
        record_property('independent_maximum', maximum)
        record_property('rendered_row', row)
        record_property('retained_runs', records)


def test_installed_hourly_audit_read_only(record_property):
    """Explicit reviewer invocation only; sends one GET and never controls audio."""
    with urlopen('http://127.0.0.1:8765/worker-audit', timeout=20) as reply:
        assert reply.status == 200
        markup = reply.read().decode()
    assert 'Past 60 minutes' in markup
    bars = {kind: float(seconds) for kind, seconds in re.findall(
        r'data-phase="([^"]+)" data-seconds="([^"]+)"', markup)}
    assert set(bars) == {'idle', 'read', 'finalize'}
    assert all(0 <= value <= 3600 for value in bars.values())
    rows = [attributes(row) for row in re.findall(r'<tr\b[^>]*data-worker-job="[^"]+"[^>]*>', markup)]
    measured = [row for row in rows if row['data-finalize']]
    assert measured
    assert any(float(row['data-maxfinalize']) > 0 for row in measured if row['data-maxfinalize'])
    record_property('entry_point', 'read-only installed GET /worker-audit; no POST, playback or restart')
    record_property('bars', bars)
    record_property('measured_rows', measured)
    record_property('stylesheets', re.findall(r'href="([^\"]+worker-audit[^\"]*)"', markup))
    record_property('page_title', re.search(r'<title>(.*?)</title>', markup, re.S).group(1))


@pytest.mark.browser
def test_installed_navigation_and_rendered_hourly_audit_read_only(page, request, record_property):
    from pathlib import Path
    from playwright.sync_api import expect

    requests, errors = [], []

    def completed(request):
        if request.resource_type in ('document', 'fetch', 'xhr'):
            response = request.response()
            requests.append({'method': request.method, 'url': request.url,
                             'status': response.status if response else None,
                             'timing': request.timing})

    page.on('requestfinished', completed)
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto('http://127.0.0.1:8765/playlists')
    page.get_by_role('button', name='Tools', exact=True).click()
    menu = page.locator('.tools-pop')
    expect(menu).to_be_visible()
    page.wait_for_function("getComputedStyle(document.querySelector('.tools-pop')).opacity === '1'")
    output = Path(request.config.getoption('output'))
    menu.screenshot(path=str(output / 'installed-worker-tools-menu.png'))
    menu.get_by_role('link', name='Audit', exact=True).click()
    page.wait_for_url('**/model-admin')
    expect(page.locator('main')).to_have_css('opacity', '1')
    opened = time.monotonic()
    page.locator('.audit-tabs').get_by_role('link', name='Worker jobs', exact=True).click()
    page.wait_for_url('**/worker-audit')
    expect(page.get_by_role('heading', name='Past 60 minutes', exact=True)).to_be_visible(timeout=30000)
    expect(page.locator('main')).to_have_css('opacity', '1')
    expect(page.locator('.wa-phase-label')).to_have_text(['Idle', 'Read', 'Finalize'])
    expect(page.get_by_role('table')).to_have_count(4)
    ready_seconds = time.monotonic() - opened
    rows = page.locator('[data-worker-job]')
    measured = rows.evaluate_all("rows => rows.filter(row => row.dataset.finalize).map(row => ({...row.dataset}))")
    assert measured
    page.screenshot(path=str(output / 'installed-worker-hourly-top-1440.png'))
    page.screenshot(path=str(output / 'installed-worker-hourly-full-1440.png'), full_page=True)
    page.locator('[data-worker-job="catalog_work_evidence"]').screenshot(
        path=str(output / 'installed-worker-catalog-work-1440.png'))
    record_property('entry_point', 'installed Playlists > visible settled Tools menu > Audit > Worker jobs; no audio or library action')
    record_property('worker_audit_navigation_seconds', time.monotonic() - opened)
    record_property('worker_audit_seconds_to_ready_before_captures', ready_seconds)
    record_property('completed_requests', requests)
    record_property('page_errors', errors)
    record_property('browser_version', page.context.browser.version)
    record_property('measured_rows', measured)
    record_property('asset_stylesheets', page.locator('link[rel="stylesheet"]').evaluate_all('links => links.map(link => link.href)'))
