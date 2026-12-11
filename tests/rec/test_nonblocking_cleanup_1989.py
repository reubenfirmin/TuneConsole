"""Regression tests for #1989: recommendation cleanup runs in bounded turns without pausing the app."""
from functools import partial
import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.legacy_recommendation_fixture_support import recommendations
from tests.repos.test_typed_recommendation_publication import plan, publish
from tests.rec.test_recommendation_retirement import orphan
from yt_playlist.rec import group_roots, rec_worker
from yt_playlist.rec.worker_queue import Job
from yt_playlist.repos import recommendation_publication as publication
from yt_playlist.web.app import create_app


def test_multiturn_cleanup_backlog_never_pauses_http_enrichment_sync_or_other_jobs(
        recommendations, monkeypatch):
    store = recommendations
    first = publish(store, plan(store, 'first'))
    publish(store, plan(store, 'second'))
    abandoned = orphan(store)
    assert store.recommendations.retirement_pending()

    # Force multiple bounded SQL cleanup turns (1 row per prefix, tight turn budget).
    monkeypatch.setattr(publication, 'cleanup_generations',
                        partial(publication.cleanup_generations, row_limit=1))
    monkeypatch.setattr(publication, 'cleanup_pools',
                        partial(publication.cleanup_pools, row_limit=1))
    calls = {'gen': 0}
    orig_gen = store.recommendations.cleanup_generations

    def bounded_gen(*args, **kwargs):
        calls['gen'] += 1
        return orig_gen(*args, **kwargs)

    monkeypatch.setattr(store.recommendations, 'cleanup_generations', bounded_gen)

    iid = store.accounts.upsert_account('Main', None, True)
    app = create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 2000., background_work=False)
    ctx = app.state.ctx
    worker = ctx.rec_worker
    worker.enabled = True
    scheduled = []
    monkeypatch.setattr(worker, '_start_loop', lambda: scheduled.append(True))

    with TestClient(app, base_url='http://127.0.0.1') as client:
        # Run one bounded retention turn while backlog remains pending.
        clock = [100.0]
        monkeypatch.setattr(rec_worker.time, 'monotonic', lambda: clock[0])
        worker._poll_retention()
        assert scheduled
        # Queue an unrelated worker job alongside retention.
        assert worker._schedule(full=False, ratings=True)
        rating_runs = []
        monkeypatch.setattr(worker.tasks, 'ratings', lambda: rating_runs.append(True) or set())

        # Foreground HTTP mutations, sync, enrichment, and discovery stay unpaused.
        assert not store.activity_paused
        assert not ctx.storage_maintenance.status()['active']
        assert client.post('/settings/lastfm-key', data={'key': 'allowed-during-cleanup'}).status_code == 204
        assert store.settings.get_setting('lastfm_api_key') == 'allowed-during-cleanup'
        assert not ctx.enrich_worker._stop()

        # Drain worker step: retention + ratings both run without pausing the app.
        list(worker._run_pending())
        assert rating_runs == [True]
        assert not store.activity_paused

        # Finish draining remaining bounded turns until obsolete data is completely collected.
        for _ in range(10):
            if not store.recommendations.retirement_pending():
                break
            group_roots.maintain_retention(store)
        assert not store.recommendations.retirement_pending()
        assert not store.conn.execute(
            'SELECT 1 FROM recommendation_generations WHERE id=?', (first.generation_id,)).fetchone()
        assert not store.conn.execute(
            'SELECT 1 FROM recommendation_pools WHERE id=?', (abandoned,)).fetchone()
        # Live recommendation output remains intact and usable throughout.
        assert store.recommendations.output('home', 'framing') == {'title': 'second'}


def test_cleanup_failure_leaves_foreground_writes_enrichment_sync_and_grooming_working(
        recommendations, monkeypatch):
    store = recommendations
    publish(store, plan(store, 'first'))
    publish(store, plan(store, 'second'))
    assert store.recommendations.retirement_pending()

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
