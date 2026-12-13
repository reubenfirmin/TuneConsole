"""Regression tests for #1989: recommendation cleanup runs in bounded turns without pausing the app."""
import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.legacy_recommendation_fixture_support import recommendations
from yt_playlist.rec import group_roots, rec_worker
from yt_playlist.rec.worker_queue import Job
from yt_playlist.web.app import create_app


def test_cleanup_failure_leaves_foreground_writes_enrichment_sync_and_grooming_working(
        recommendations, monkeypatch):
    store = recommendations

    def failing_retention(_store):
        raise OSError('disk busy during cleanup')

    monkeypatch.setattr(group_roots, 'maintain_retention', failing_retention)

    iid = store.accounts.upsert_account('Main', None, True)
    app = create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 2000., background_work=False)
    ctx = app.state.ctx
    worker = ctx.rec_worker
    worker.enabled = True
    monkeypatch.setattr(worker, '_start_loop', lambda: None)
    home_runs = []
    monkeypatch.setattr(worker.tasks, 'home', lambda: home_runs.append(True) or False)

    with TestClient(app, base_url='http://127.0.0.1') as client:
        assert worker._schedule(full=False, retention=True, home=True)
        list(worker._run_pending())

        # Failure in derived-history retirement neither pauses the app nor stops unrelated Home preparation.
        assert home_runs == [True]
        assert not store.activity_paused
        assert not ctx.storage_maintenance.status()['active']
        assert worker.retention.progress['derived history retirement'].failures == 1
        assert worker.retention.progress['derived history retirement'].pending is True
        assert not ctx.enrich_worker._stop()
        assert client.post('/settings/lastfm-key', data={'key': 'allowed-after-failure'}).status_code == 204
        assert store.settings.get_setting('lastfm_api_key') == 'allowed-after-failure'
        # Incoming worker schedules continue to merge and run normally.
        assert worker._schedule(full=False, home=True)
        assert worker.jobs.has(Job.HOME)
