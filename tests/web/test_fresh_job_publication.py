"""Explicit discovery jobs must not report an uncommitted ranking as complete."""
import logging
from types import SimpleNamespace

import pytest

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.composition import mode_composition, pool_composition
from yt_playlist.web import jobs


@pytest.mark.parametrize('result,failed', [
    (True, False), (False, False), (ActionInputError('fresh_preferences_changed'), True),
])
def test_fresh_job_finishes_one_batch_without_repeating_discovery(monkeypatch, result, failed):
    calls, discovered = [], []
    monkeypatch.setattr(pool_composition, 'fresh', lambda owner:
        SimpleNamespace(populate=lambda *args, **kwargs: discovered.append(args)))
    def prepare(*args):
        calls.append(args)
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(mode_composition, 'scheduled', prepare)
    monkeypatch.setattr(jobs, 'activity_for', lambda ctx: SimpleNamespace(
        start_worker=lambda run, **kwargs: run()))
    ctx = SimpleNamespace(store=object(), now_fn=lambda: 1, jobs=jobs.SyncJobs(), client_provider=lambda: {},
        logger=logging.getLogger(__name__))
    parameters = {'include_genres': ['jazz'], 'avoid_genres': []}
    job = jobs.start_fresh_pool(ctx, parameters)
    assert job.done and job.result is None
    assert len(discovered) == 1 and calls == [(ctx.store, 1)]
    assert bool(job.error) == failed
    if failed:
        assert job.validation_code == 'fresh_preferences_changed'
        assert job.error == 'Your mix settings changed. Try finding fresh songs again.'
