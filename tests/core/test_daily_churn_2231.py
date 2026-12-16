"""Focused regression tests for #2231 (embedding rebuild cadence and listening_chunk churn)."""
import json
from pathlib import Path
import time

import pytest

from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema
from yt_playlist.controllers.analytics_preparation import ListeningPreparation
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.rec import maintenance, progressive


@pytest.fixture(scope='module')
def _schema():
    with bounded_consumer_schema((('rock', 'Rock'),)) as source:
        yield source


@pytest.fixture
def store(tmp_path, _schema):
    with _file_consumer_store(tmp_path, _schema) as database:
        try:
            yield database
        finally:
            database.retention.close()


def test_2231_full_embedding_rebuild_waits_for_6h_or_50_evidence_changes():
    previous = {'at': 1000.0, 'rows': 1000, 'config': ('svd', 64, '0', '1')}
    config = ('svd', 64, '0', '1')

    # Small listening increments (4, 10, 49 plays) within 6 hours do NOT trigger a full rebuild.
    assert not progressive.full_due_values(previous, config, 'fit-1', 'afit-1', 0, 4, 1000.0 + 900)
    assert not progressive.full_due_values(previous, config, 'fit-1', 'afit-1', 1, 49, 1000.0 + 6 * 3600 - 1)

    # 50+ listening evidence changes OR 6 hours elapsed with pending evidence triggers a rebuild.
    assert progressive.full_due_values(previous, config, 'fit-1', 'afit-1', 0, 50, 1000.0 + 60)
    assert progressive.full_due_values(previous, config, 'fit-1', 'afit-1', 0, 1, 1000.0 + 6 * 3600)

    # Missing fit or config change still rebuilds immediately.
    assert progressive.full_due_values(previous, config, '', 'afit-1', 0, 0, 1000.0)
    assert progressive.full_due_values(previous, ('svd', 128, '0', '1'), 'fit-1', 'afit-1', 0, 0, 1000.0)

    # Basis aged-evidence threshold is also 6 hours.
    assert progressive.basis_reason({'at': 1000.0, 'rows': 1000}, changed=1, has_model=True,
                                    has_evidence=True, coherent=True,
                                    genre_revision=progressive.genre_catalog.REVISION, now=1000.0 + 900) is None
    assert progressive.basis_reason({'at': 1000.0, 'rows': 1000}, changed=1, has_model=True,
                                    has_evidence=True, coherent=True,
                                    genre_revision=progressive.genre_catalog.REVISION,
                                    now=1000.0 + 6 * 3600) == 'aged-evidence'


def test_2231_listening_chunks_reuse_unchanged_files_and_discard_aborted_pending(store, monkeypatch):
    import hashlib

    now = 10_000.0

    def make_chunk(label, plays):
        raw = json.dumps({'columns': ['month', 'plays'], 'rows': [[label, plays]], 'catalog': {}})
        key = hashlib.sha256(raw.encode()).hexdigest()[:24]
        return key, raw

    k1, r1 = make_chunk('2025-01', 10)
    k2, r2 = make_chunk('2025-02', 20)
    k3, r3 = make_chunk('2025-03', 30)
    k3_new, r3_new = make_chunk('2025-03', 31)
    chunks_v1 = {k1: r1, k2: r2, k3: r3}

    def make_manifest(gen, at, chunks):
        return json.dumps({
            'schema': 1, 'generation': gen, 'timezone': 'UTC', 'built_at': at,
            'chunks': [{'key': k, 'from': '2025-01-01', 'until': '2025-03-28', 'bytes': len(chunks[k].encode())}
                       for k in sorted(chunks)],
        })

    manifest_v1 = make_manifest('1' * 24, now, chunks_v1)
    edition_v1 = json.dumps({'available': True, 'headline': 'v1'})

    # Generation 1 writes all 5 files (3 chunks + manifest + edition).
    gen1 = store.listening_analytics.prepare_generation(chunks_v1, manifest_v1, edition_v1, now, input_revision=1)
    assert all(fid is not None for fid in gen1.file_ids)
    assert len(gen1.file_ids) == 5
    store.listening_analytics.publish_generation(gen1, 'UTC')

    pending_count = lambda: store.conn.execute(
        "SELECT COUNT(*) FROM collection_file_writes WHERE kind='recommendation-output' AND file_status='pending'"
    ).fetchone()[0]
    assert pending_count() == 0
    files_after_gen1 = {
        (row[0], row[1]): row[2] for row in gen1.durable
    }

    # Generation 2 changes ONLY chunk 3 and manifest; chunks 1, 2, and edition are identical -> reused!
    chunks_v2 = {k1: r1, k2: r2, k3_new: r3_new}
    manifest_v2 = make_manifest('2' * 24, now + 900, chunks_v2)
    gen2 = store.listening_analytics.prepare_generation(chunks_v2, manifest_v2, edition_v1, now + 900, input_revision=2)
    by_key = {(row[0], row[1]): (fid, row[2]) for fid, row in zip(gen2.file_ids, gen2.durable)}
    assert by_key['listening_chunk', k1] == (None, files_after_gen1['listening_chunk', k1])
    assert by_key['listening_chunk', k2] == (None, files_after_gen1['listening_chunk', k2])
    assert by_key['listening_edition', ''] == (None, files_after_gen1['listening_edition', ''])
    assert by_key['listening_chunk', k3_new][0] is not None
    assert by_key['listening_analytics', ''][0] is not None
    assert sum(1 for fid in gen2.file_ids if fid is not None) == 2

    # Simulate publish decline (concurrent revision conflict): newly created pending files & SQL rows are discarded,
    # while reused files from gen1 remain intact and readable!
    created_paths = [Path(row[2]) for fid, row in zip(gen2.file_ids, gen2.durable) if fid is not None]
    assert all(p.is_file() for p in created_paths)
    assert pending_count() == 2
    store.listening_analytics.discard_generation(gen2)
    assert pending_count() == 0
    assert all(not p.exists() for p in created_paths)
    for k, expected in chunks_v1.items():
        assert Path(files_after_gen1['listening_chunk', k]).is_file()
        assert json.loads(store.listening_analytics.encoded('listening_chunk:' + k)) == json.loads(expected)

    # Simulate mid-loop WorkBudgetExceeded cancellation inside prepare_generation(): partial pending files are cleaned up!
    original_reserve = store.listening_analytics.repository.reserve_file
    calls = 0

    def cancel_on_second(surface, key, integrity):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise WorkBudgetExceeded('preempted')
        return original_reserve(surface, key, integrity)

    monkeypatch.setattr(store.listening_analytics.repository, 'reserve_file', cancel_on_second)
    with pytest.raises(WorkBudgetExceeded):
        store.listening_analytics.prepare_generation(chunks_v2, manifest_v2, edition_v1, now + 1800, input_revision=3)
    assert pending_count() == 0

    # Publishing a mixed reused + newly-written generation succeeds and preserves every chunk.
    monkeypatch.setattr(store.listening_analytics.repository, 'reserve_file', original_reserve)
    gen3 = store.listening_analytics.prepare_generation(chunks_v2, manifest_v2, edition_v1, now + 1800, input_revision=3)
    assert sum(1 for fid in gen3.file_ids if fid is not None) == 2
    store.listening_analytics.publish_generation(gen3, 'UTC')
    assert pending_count() == 0
    for k, expected in chunks_v2.items():
        assert json.loads(store.listening_analytics.encoded('listening_chunk:' + k)) == json.loads(expected)
    assert store.conn.execute('PRAGMA foreign_key_check').fetchone() is None


def test_2231_analytics_projection_cooldown_is_15_minutes(store, monkeypatch):
    from yt_playlist.rec import listening_analytics, summary_inputs

    clock = [5000.0]
    monkeypatch.setattr(maintenance.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(summary_inputs, 'inputs', lambda *_args, **_kwargs: ('fp', True))
    monkeypatch.setattr(listening_analytics, 'build', lambda *_args, **_kwargs: {'ok': True})

    projections = maintenance.Projections(
        store, lambda: 1000.0, maintenance.threading.Lock(),
        accepting=lambda: True, schedule=lambda _p: True,
        execute=lambda _name, target, *args: target(*args),
    )
    assert projections.run('analytics') == {'ok': True}
    assert projections.retry['analytics'].retry_at == 5000.0 + 900
