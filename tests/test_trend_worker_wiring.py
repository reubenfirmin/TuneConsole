"""Failed fits retain the published model; auxiliary failures retain their own retry state."""
import logging
import threading
from types import SimpleNamespace

import pytest

from yt_playlist.rec import model_selection, rec_worker
from yt_playlist.composition import model_composition, pool_composition


@pytest.mark.parametrize("module,method,warning", [
    (model_composition, "preparation", None),
    (model_selection, "maintain", "automatic model comparison failed"),
    (pool_composition, "scheduled", "rec bundle preparation failed"),
], ids=["models", "model-selection", "mode-bundles"])
@pytest.mark.parametrize("fail", [False, True], ids=["success", "failure"])
def test_rebuild_materializes_views_under_a_guard(store, monkeypatch, caplog, module, method, warning, fail):
    monkeypatch.setattr(model_composition, "preparation", lambda owner:
        SimpleNamespace(rebuild=lambda now, **options: {}))
    monkeypatch.setattr(model_selection, "maintain", lambda *args, **kwargs: None)
    monkeypatch.setattr(pool_composition, "scheduled", lambda *args, **kwargs: False)
    calls = []

    def materialize(actual_store, now, **kwargs):
        calls.append((actual_store, now))
        logging.getLogger('yt_playlist.database').warning('Slow SQL: unrelated diagnostic during rebuild')
        if fail:
            raise RuntimeError("injected materialization failure")
        return {}

    if module is model_composition:
        monkeypatch.setattr(module, method, lambda owner:
            SimpleNamespace(rebuild=lambda now, **options: materialize(owner, now, **options)))
    else:
        monkeypatch.setattr(module, method, materialize)
    ctx = SimpleNamespace(store=store, now_fn=lambda: 1234.0, logger=logging.getLogger("test.rebuild"))
    worker = rec_worker.RecWorker(ctx)
    monkeypatch.setattr(worker.tasks, 'home', lambda: False)
    groups_started, release_groups = threading.Event(), threading.Event()

    def prepare_groups():
        groups_started.set()
        assert release_groups.wait(5)

    monkeypatch.setattr(worker, '_prepare_groups', prepare_groups)
    try:
        with caplog.at_level(logging.WARNING, logger=ctx.logger.name):
            if fail and module is model_composition:
                with pytest.raises(RuntimeError, match="injected materialization failure"):
                    worker.rebuild()
            else:
                worker.rebuild()
        # Successful bundles hand off shadow grouping after the direct rebuild.
        # It owns Activity while queued/running, without showing a model spinner.
        handoff = not (fail and module in (model_composition, pool_composition))
        if handoff:
            assert groups_started.wait(5)
            assert not worker.busy
            assert worker.work.active == ('recommendation updates',)
            assert not worker.work.wait(0)
        else:
            assert not groups_started.is_set() and not worker.work.active
        assert worker.jobs.retry['bundles'].dirty == (fail and module is pool_composition)
    finally:
        release_groups.set()
        worker.shutdown()
        assert worker.work.wait(5)
        worker.finish_shutdown()

    assert calls == [(store, 1234.0)]
    assert not worker.busy and not worker.work.active
    assert worker.work.wait(0)
    assert ('yt_playlist.database', logging.WARNING,
            'Slow SQL: unrelated diagnostic during rebuild') in caplog.record_tuples
    records = [record for record in caplog.records if record.name == ctx.logger.name]
    if fail and warning:
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert warning in records[0].getMessage()
    else:
        assert not records
