"""Regression tests for #2268: file collectors must never self-deadlock on RequestRead."""
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor

import pytest

from yt_playlist.core import db_context, fao, file_collection, file_paths
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.core.worker_coordinator import BACKGROUND, WorkerCoordinator


def _plant_old_file(path, payload, *, mtime):
    fao.write(path, payload)
    metadata = replace(fao.read(path).info, mtime_ns=int(mtime * 10**9), ctime_ns=int(mtime * 10**9))
    fao.write(path, fao.Content(payload, metadata=metadata))


def test_retained_reader_fails_fast_when_same_thread_holds_collector(tmp_path):
    root = tmp_path / 'domain'
    with file_collection.collector(root) as admitted:
        assert admitted is True
        with pytest.raises(RuntimeError, match='holding collector lock on the same thread'):
            with file_collection.retained_reader(root):
                pass


def test_explicit_retained_reader_still_defers_collector(tmp_path):
    root = tmp_path / 'domain'
    with file_collection.retained_reader(root):
        with file_collection.collector(root) as admitted:
            assert admitted is False


def test_foreground_request_read_bounds_retained_reader_wait(file_backed_store, monkeypatch):
    monkeypatch.setattr(db_context, '_REQUEST_READ_SECONDS', 0.15)
    root = file_backed_store.embeddings.files.root
    with file_collection.collector(root) as admitted:
        assert admitted is True
        with ThreadPoolExecutor(max_workers=1) as pool:
            def open_foreground_reader():
                with db_context.RequestRead(file_backed_store).entered():
                    return file_backed_store.settings.get_setting('missing')

            with pytest.raises(WorkBudgetExceeded):
                pool.submit(open_foreground_reader).result(timeout=5)


@pytest.mark.parametrize('prime_reader', [False, True], ids=['lazy-view', 'open-view'])
def test_background_collectors_do_not_deadlock_or_starve_under_coordinator_request_read(
        file_backed_store, prime_reader):
    store = file_backed_store
    now = 1_800_000_000.0
    old_mtime = now - file_collection.ORPHAN_GRACE_SECONDS - 120

    emb_orphan = store.embeddings.files.root / 'recording' / 'aa' / ('a' * 64 + '.bin')
    _plant_old_file(emb_orphan, b'orphan-embedding', mtime=old_mtime)

    prof_orphan = store.musical_profiles.files.root / file_paths.profile_record_path('recording', 1)
    _plant_old_file(prof_orphan, b'{}', mtime=old_mtime)

    prov_orphan = store.vibe_predictions.provenance.root / 'by-id' / '01' / '1.json'
    _plant_old_file(prov_orphan, b'{"format":1,"calculations":{}}', mtime=old_mtime)

    model_orphan = store.vibe_models.files.root / 'by-id' / '01' / '1.json'
    _plant_old_file(model_orphan, b'{}', mtime=old_mtime)

    coordinator = WorkerCoordinator(writer=store)
    try:
        def run_collectors():
            if prime_reader:
                # Open RequestRead._view before collecting to verify ambient
                # shared leases are released rather than starving collection.
                store.settings.get_setting('last_sync_at')
            emb_removed = store.embeddings.collect(now, limit=64)
            prof_removed = store.musical_profiles.collect(now, limit=64)
            prov_examined = store.vibe_predictions.collect_provenance(now, limit=64)
            model_removed = store.vibe_models.collect(now, limit=64)
            # Confirm normal RequestRead reopens cleanly after collection.
            store.settings.get_setting('last_sync_at')
            return emb_removed, prof_removed, prov_examined, model_removed

        result = coordinator.submit(run_collectors, name='retention-check', priority=BACKGROUND).result(timeout=10)
        assert result[0] == 1
        assert result[1] == 1
        assert result[2] >= 1
        assert result[3] == 1
        assert not emb_orphan.exists()
        assert not prof_orphan.exists()
        assert not prov_orphan.exists()
        assert not model_orphan.exists()
    finally:
        coordinator.shutdown()
