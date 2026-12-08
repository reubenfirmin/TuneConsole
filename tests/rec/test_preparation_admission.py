"""Scheduled grooming admits content and ratings beside independently backed-off pools."""
from types import SimpleNamespace

import pytest

from tests.test_mode_refresh_worker import scheduled
from yt_playlist.rec import candidate_refresh, rec_worker
from yt_playlist.composition import mode_composition
from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.rec.worker_queue import Job


@pytest.mark.parametrize('retry_pending', [False, True])
@pytest.mark.parametrize('pool_outcome', ['deferred', 'failure', 'success', 'policy-capacity'])
def test_ticker_admits_content_beside_pool_retries(scheduled, monkeypatch, retry_pending, pool_outcome):
    worker, targets = scheduled
    clock, calls = [100.0], []
    monkeypatch.setattr(rec_worker, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    worker.ctx.now_fn = lambda: 2000.0 + clock[0] - 100.0
    monkeypatch.setattr(worker, '_prepare_mix_listening', lambda: None)
    monkeypatch.setattr(worker.preparation, 'due', lambda now: True)
    monkeypatch.setattr(worker.preparation, 'full_due', lambda now: False)
    monkeypatch.setattr(worker.preparation, 'capture',
                        lambda now: calls.append(('content', clock[0])) or False)
    monkeypatch.setattr(worker.preparation, 'fit', lambda now: False)
    monkeypatch.setattr(worker.tasks, 'ratings',
                        lambda: calls.append(('ratings', clock[0])) or set())
    for name in ('groups_due', 'choices_due', 'tv_due'):
        monkeypatch.setattr(MaintenanceCommands, name, lambda *_args, **_kwargs: False)

    def pools(*args):
        calls.append(('pools', clock[0]))
        if pool_outcome == 'policy-capacity':
            from yt_playlist.core.policy_config import PolicyCapacityFull
            raise PolicyCapacityFull(131000, 60000000, 1024, 500000)
        if pool_outcome == 'failure':
            raise RuntimeError('pool unavailable')
        return {'built_at': worker.ctx.now_fn()} if pool_outcome == 'success' else None

    monkeypatch.setattr(mode_composition, 'preparation', lambda owner, *, checkpoint=None:
                        SimpleNamespace(prepare=pools))
    worker.jobs.retry[Job.BUNDLES].dirty = retry_pending
    for _ in range(6):
        worker._groom()
        while targets:
            targets.pop(0)()
        clock[0] += worker.groom_interval_s
    content = [at for kind, at in calls if kind == 'content']
    ratings = [at for kind, at in calls if kind == 'ratings']
    pools = [at for kind, at in calls if kind == 'pools']
    assert len(content) == 6 and ratings == content
    assert len(pools) >= 2
    assert all(b - a >= candidate_refresh.CHECK_INTERVAL_S for a, b in zip(pools, pools[1:]))
    assert not worker._running and not worker.jobs


def test_queued_preparation_coalesces_and_shutdown_closes_admission(scheduled, monkeypatch):
    worker, targets = scheduled
    monkeypatch.setattr(worker, '_prepare_mix_listening', lambda: None)
    monkeypatch.setattr(worker.preparation, 'due', lambda now: True)
    worker._schedule(full=False, bundles=True)
    for _ in range(10):
        worker._groom()
    assert len(targets) == 1 and worker.jobs.has(Job.PREPARE)
    worker.shutdown()
    worker._groom()
    assert not worker.jobs
    targets.pop()()
    assert not worker.work.active
