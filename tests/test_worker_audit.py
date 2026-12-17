"""The local worker audit reports only values backed by retained run facts."""
from fastapi.testclient import TestClient
import pytest

from yt_playlist.controllers.worker_audit import FREQUENCY_GROUPS, OTHER_JOBS, ON_DEMAND_JOBS, PURPOSE_SUMMARIES, RECOMMENDATION_JOBS, inventory, page
from yt_playlist.composition import updatecheck
from yt_playlist.rec.worker_queue import Job
from yt_playlist.web.app import create_app


def test_inventory_covers_scheduler_jobs_and_keeps_unknown_values_blank():
    assert set(RECOMMENDATION_JOBS) == set(Job)
    assert len({job[0] for job in OTHER_JOBS}) == len(OTHER_JOBS)
    assert len({job[0] for job in ON_DEMAND_JOBS}) == len(ON_DEMAND_JOBS)
    scheduled = [key for _, keys in FREQUENCY_GROUPS for key in keys]
    assert len(scheduled) == len(set(scheduled))
    assert set(scheduled) == ({job.value for job in Job} | {job[0] for job in OTHER_JOBS}
                              | {job[0] for job in ON_DEMAND_JOBS})
    assert set(PURPOSE_SUMMARIES) == set(scheduled)
    groups = inventory([], now=100_000)
    assert [name for name, _ in groups] == [
        'Frequent checks', 'Regular maintenance', 'After music changes', 'On request or occasionally',
    ]
    rows = [row for _, jobs in groups for row in jobs]
    assert len(rows) == len(Job) + len(OTHER_JOBS) + len(ON_DEMAND_JOBS)
    assert all(row['purpose'] and row['schedule'] for row in rows)
    assert all(row['purpose_summary'] for row in rows)
    assert all(row['last_ran'] is None and row['duration'] is None and row['result'] is None
               and row['runs_24h'] is None and row['runtime_24h'] is None for row in rows)


def test_jobs_use_the_same_execution_facts_and_24_hour_window():
    runs = [
        dict(job='enrichment', started_at=1, finished_at=2, duration=1, status='completed'),
        dict(job='enrichment', started_at=99_990, finished_at=99_995, duration=5, status='completed'),
        dict(job='enrichment', started_at=99_996, finished_at=99_999, duration=3,
             status='completed', result='1,201 processed'),
        dict(job='radio_now', started_at=99_998, finished_at=99_999, duration=.125, status='failed'),
    ]
    rows = {row['key']: row for _, jobs in inventory(runs, now=100_000) for row in jobs}
    row = rows['enrichment']
    assert row['last_ran'] is not None
    assert row['result'] == 'Completed: 1,201 processed'
    assert row['runs_24h'] == 2
    assert row['duration'] == '3.00 s'
    assert row['duration_seconds'] == 3
    assert row['runtime_24h'] == '8.00 s'
    assert row['runtime_24h_seconds'] == 8
    assert row['last_ran']['timestamp'] == 99_996
    assert rows['radio_now']['result'] == 'Failed'
    assert rows['radio_now']['runtime_24h'] == '125.0 ms'


def test_latest_result_is_selected_before_formatting_history(monkeypatch):
    from yt_playlist.controllers import worker_audit

    runs = [dict(job='enrichment', started_at=n, finished_at=n + 1,
                 duration=1, status='completed') for n in range(100)]
    # File order need not be completion order, and the last tied result wins.
    runs = [runs[-1], *runs[:-1], dict(runs[-1], status='failed')]
    duration = worker_audit._duration
    formatted = []
    def format_duration(seconds):
        formatted.append(seconds)
        return duration(seconds)
    monkeypatch.setattr(worker_audit, '_duration', format_duration)
    rows = {row['key']: row for _, jobs in inventory(runs, now=100) for row in jobs}
    assert rows['enrichment']['last_ran']['timestamp'] == 99
    assert rows['enrichment']['result'] == 'Failed'
    assert rows['enrichment']['runs_24h'] == 101
    assert rows['enrichment']['runtime_24h_seconds'] == 101
    assert formatted == [1, 101]


def test_worker_audit_route_is_dev_only(store, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '1.0.0.dev1')
    with TestClient(create_app(store, lambda: {}, background_work=False),
                    base_url='http://127.0.0.1') as client:
        response = client.get('/worker-audit')
        assert response.status_code == 200
        assert 'href="/worker-audit" aria-current="page"' in response.text
        assert 'data-worker-job="enrichment"' in response.text
        assert 'data-worker-job="library_taste"' in response.text
        assert 'Runs in 24 hours' in response.text

    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '1.0.0')
    monkeypatch.setattr(updatecheck, '_is_editable_install', lambda: False)
    with TestClient(create_app(store, lambda: {}, background_work=False),
                    base_url='http://127.0.0.1') as client:
        assert client.get('/worker-audit').status_code == 404
        assert 'href="/worker-audit"' not in client.get('/network').text


def test_phase_chart_duration_rounding_carries_into_minutes():
    phases = [dict(id='idle', started_at=0, finished_at=779.99, jobs=[],
                   timeline=[[779_990_000_000, 'idle', [], []]])]
    idle, _, _ = page([], phases, now=779.99)['phase_chart']
    assert idle['duration'] == '13 min 0.0 s'
    assert idle['seconds'] == 779.99


def test_audit_reads_shared_worker_history_after_app_restart(store, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '1.0.0.dev1')
    app = create_app(store, lambda: {}, background_work=False)
    ctx = app.state.ctx
    ctx.work.run_worker('catalog_groom', lambda: 7)
    ctx.work.run_worker('radio_now', lambda: {'status': 'deferred'})
    monkeypatch.setattr(store.enrichment_reports, 'run_timelines',
                        lambda: pytest.fail('The audit must not infer worker executions from enrichment dates'))
    restarted = create_app(store, lambda: {}, background_work=False)
    with TestClient(restarted, base_url='http://127.0.0.1') as client:
        response = client.get('/worker-audit')
    assert response.status_code == 200
    assert 'Completed: 7 processed' in response.text
    assert 'Deferred' in response.text
