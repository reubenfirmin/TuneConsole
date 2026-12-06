"""Actual retained diagnostic history through an isolated ordinary audit route."""
from collections import defaultdict
from html import unescape
import json
from pathlib import Path
import re
import time

from fastapi.testclient import TestClient
import pytest

from tests.web.check_worker_phase_audit_review import attributes
from yt_playlist.core import updatecheck
from yt_playlist.core.worker_ledger import WorkerLedger
from yt_playlist.web.app import create_app


def test_actual_retained_history_http_matches_independently_selected_saved_runs(
        file_backed_store, monkeypatch, record_property):
    directory = Path('/home/rfirmin/.local/share/yt-playlist/logs/worker-executions')
    if not directory.is_dir():
        pytest.skip('Explicit local review needs installed diagnostic history')
    retained = WorkerLedger(directory)
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    app = create_app(file_backed_store, dict, background_work=False)
    executions = app.state.ctx.work.executions
    private = executions.ledger

    class ReadOnlyHistory:
        # All app-generated records stay in the fixture's original private log.
        # Only the ordinary audit read consumes the installed retained files.
        def append(self, record):
            private.append(record)

        def audit(self, now_fn):
            return retained.audit(now_fn)

    executions.ledger = ReadOnlyHistory()
    captured = []
    timings = executions.timings

    def observed_timings():
        result = timings()
        captured.append(result)
        return result

    monkeypatch.setattr(executions, 'timings', observed_timings)
    report = {'entry': 'private full app GET /worker-audit with read-only installed history',
              'controlled': 'Private app diagnostics go to its temporary ledger; no installed append or DB access'}
    with TestClient(app, base_url='http://localhost') as http:
        start = time.perf_counter()
        first = http.get('/worker-audit')
        report['cold_http_seconds'] = time.perf_counter() - start
        assert first.status_code == 200
        start = time.perf_counter()
        response = http.get('/worker-audit')
        report['warm_http_seconds'] = time.perf_counter() - start
        assert response.status_code == 200
        now, phases = captured[-1]
        # Capture complete prefixes the app actually consumed. An external
        # append after this point is outside this independent comparison.
        prefixes = dict(retained._offsets)
        raw = [row for name, (_, offset) in sorted(prefixes.items())
               for _, row in retained._read(directory / name, 0, offset)
               if row is not None]
        runs = [row for row in raw if row.get('kind') != 'phases']
        latest, counts, durations = {}, defaultdict(int), defaultdict(float)
        for row in runs:
            job = row['job']
            if job not in latest or row['finished_at'] >= latest[job]['finished_at']:
                latest[job] = row
            if now - 86400 <= row['finished_at'] <= now:
                counts[job] += 1
                durations[job] += row['duration']
        markup = re.findall(r'<tr\b[^>]*data-worker-job="[^"]+"[^>]*>', response.text)
        rendered = {fields['data-worker-job']: fields for row in markup
                    if (fields := attributes(row))}
        matched = []
        for job, fields in rendered.items():
            if job not in latest:
                assert fields['data-duration'] == fields['data-runs'] == fields['data-runtime'] == ''
                continue
            row = latest[job]
            assert float(fields['data-last']) == row['started_at']
            assert float(fields['data-duration']) == row['duration']
            expected_result = row['status'].replace('_', ' ').capitalize()
            if row.get('result'):
                expected_result += ': ' + row['result']
            assert unescape(fields['data-result']) == expected_result
            assert int(fields['data-runs']) == counts[job]
            assert float(fields['data-runtime']) == pytest.approx(durations[job])
            intervals = [phase for observation in phases for phase in observation['phases']
                         if phase['job'] == job and phase['finished_at'] > now - 3600
                         and phase['started_at'] < now]
            if intervals:
                elapsed = {kind: sum(max(0, min(now, phase['finished_at']) -
                        max(now - 3600, phase['started_at'])) for phase in intervals
                        if phase['phase'] == kind) for kind in ('read', 'finalize')}
                if sum(elapsed.values()):
                    assert float(fields['data-finalize']) == pytest.approx(
                        100 * elapsed['finalize'] / sum(elapsed.values()))
                finalizers = [phase['call_duration'] for phase in intervals if phase['phase'] == 'finalize']
                if finalizers:
                    assert float(fields['data-maxfinalize']) == max(finalizers)
            matched.append(job)
        assert matched
        report.update(bytes=sum(offset for _, offset in prefixes.values()),
                      files=len(prefixes), raw_runs=len(runs), matched_jobs=matched,
                      snapshot_at=now, displayed_rows=rendered)
        record_property('observed', json.dumps(report))


@pytest.mark.browser
def test_installed_worker_audit_return_visit(page, request, record_property):
    """A return visit challenges whether the running backend reuses its reads."""
    from playwright.sync_api import expect

    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    report = {'entry': 'Installed Audit page, Worker jobs, Model map, Worker jobs',
              'scope': 'Ordinary read navigation; no playback or library action',
              'visits': [], 'requests': []}

    def completed(request):
        if request.url.split('?')[0].endswith('/worker-audit'):
            reply = request.response()
            report['requests'].append({'url': request.url,
                'status': reply.status if reply else None, 'timing': request.timing})

    page.on('requestfinished', completed)
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto('http://127.0.0.1:8765/model-admin')
    for index in range(2):
        old = page.locator('#app-page').element_handle()
        opened = time.perf_counter()
        page.locator('.audit-tabs').get_by_role('link', name='Worker jobs', exact=True).click()
        page.wait_for_url('**/worker-audit')
        old.wait_for_element_state('hidden', timeout=30000)
        expect(page.get_by_role('heading', name='Worker jobs', exact=True)).to_be_visible(timeout=30000)
        expect(page.locator('main')).to_have_css('opacity', '1', timeout=30000)
        report['visits'].append({'seconds_to_usable': time.perf_counter() - opened,
            'stylesheets': page.locator('link[rel="stylesheet"]').evaluate_all('rows => rows.map(row => row.href)'),
            'chart_tracks': page.locator('.wa-phase-track').count(),
            'jobs': page.locator('[data-worker-job]').evaluate_all('rows => rows.map(row => ({...row.dataset}))')})
        (output / 'return-visits.json').write_text(json.dumps(report, indent=2))
        page.screenshot(path=str(output / f'worker-return-{index + 1}.png'), full_page=True)
        if index == 0:
            old = page.locator('#app-page').element_handle()
            page.locator('.audit-tabs').get_by_role('link', name='Model map', exact=True).click()
            page.wait_for_url('**/model-admin')
            old.wait_for_element_state('hidden', timeout=30000)
    record_property('observed', json.dumps(report))
