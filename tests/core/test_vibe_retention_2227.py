"""Focused regression checks for #2227 (vibe-models retention and 7-day superseded predictions)."""
from dataclasses import replace
import time

import pytest

from tests.core.test_vibe_provenance import evidence, shared_receipt
from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema
from yt_playlist.core import fao, vibe_history, vibe_model_files, vibe_models, vibe_provenance
from yt_playlist.core.db_writes import atomic_write


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """Vibe retention tests do not construct the web application."""


@pytest.fixture(scope='module')
def _schema():
    with bounded_consumer_schema((('rock', 'Rock'), ('jazz', 'Jazz'))) as source:
        yield source


@pytest.fixture
def store(tmp_path, _schema):
    with _file_consumer_store(tmp_path, _schema) as database:
        try:
            yield database
        finally:
            database.retention.close()


def _set_times(path, *, mtime_s, ctime_s):
    with fao.read(path) as content:
        data, info = content.read(), content.info
    fao.write(path, fao.Content(data, metadata=replace(
        info, mtime_ns=int(mtime_s * 10**9), ctime_ns=int(ctime_s * 10**9))))


def test_2227_superseded_prediction_models_retire_while_current_model_survives(store):
    now = time.time()
    pid, mids, artist, rid = evidence(store)
    old_receipt, old_value = shared_receipt(store, mids, artist)
    new_value = {**old_value, 'diagnostics': {**old_value['diagnostics'], 'generation': 'current'}}
    new_gen, staged = store.vibe_models.stage(new_value)
    try:
        store.vibe_models.publish(staged)
    finally:
        staged.close()
    new_receipt = vibe_model_files.receipt(new_gen, [artist], 0.01, 0.1)

    # Also stage & publish the old model as a reserved by-id file.
    old_gen, old_staged = store.vibe_models.stage(old_value)
    try:
        store.vibe_models.publish(old_staged)
    finally:
        old_staged.close()

    with atomic_write(store):
        vibe_provenance.publish_many(store.conn, [(pid, old_receipt, [artist])])
        new_pid = vibe_provenance.next_id(store.conn)
        store.conn.execute(
            'INSERT INTO predictions(id,recording_id,vibe,score,support,kind,predicted_at) '
            "VALUES (?,?,'relax',.6,1,'artist',?)", (new_pid, rid, now - 100))
        vibe_provenance.publish_many(store.conn, [(new_pid, new_receipt, [artist])])
        # Only new_pid is current in recording_vibes; pid is superseded.
        store.conn.execute(
            'INSERT INTO recording_vibes '
            '(recording_id,vibe,score,support,source,measurement_id,prediction_id,artist_key,subgenre_key,recordings,variance) '
            "VALUES (?,'relax',.6,1,'artist',NULL,?,NULL,NULL,NULL,NULL)",
            (rid, new_pid))

    root = vibe_models.directory(store.conn)
    old_by_id = root / vibe_model_files.relative(old_staged.file_id)
    old_legacy = root / vibe_model_files.relative(old_gen)
    current_by_id = root / vibe_model_files.relative(staged.file_id)
    for path in (old_by_id, old_legacy, current_by_id):
        _set_times(path, mtime_s=now - 20 * 60, ctime_s=now)

    # Superseded prediction's model is no longer considered referenced, even though
    # its prediction row still exists with provenance_state='ready'.
    assert not store.vibe_models.repository.referenced(old_staged.file_id)
    assert store.vibe_models.repository.referenced(staged.file_id)

    removed = store.vibe_models.collect(now)
    assert removed == 2  # old_by_id and old_legacy both removed
    assert not old_by_id.exists()
    assert not old_legacy.exists()
    assert current_by_id.is_file()
    # Dead vibe-model receipt row for old_staged was deleted from collection_file_writes.
    assert store.conn.execute(
        "SELECT 1 FROM collection_file_writes WHERE kind='vibe-model' AND CAST(owner_id AS INTEGER)=?",
        (old_staged.file_id,)).fetchone() is None
    assert store.conn.execute(
        "SELECT 1 FROM collection_file_writes WHERE kind='vibe-model' AND CAST(owner_id AS INTEGER)=?",
        (staged.file_id,)).fetchone() is not None
    # Next reservation stays strictly monotonic (never reuses deleted old_staged.file_id).
    next_id = store.vibe_models.repository.reserve_file(old_gen, 128)
    assert next_id > max(staged.file_id, old_staged.file_id)


def test_2227_vibe_models_drain_more_than_16_files_by_mtime(store):
    now = time.time()
    _pid, mids, artist, _rid = evidence(store)
    _receipt, base = shared_receipt(store, mids, artist)
    root = vibe_models.directory(store.conn)
    staged_paths = []
    staged_ids = []
    for index in range(25):
        value = {**base, 'diagnostics': {**base['diagnostics'], 'seq': index}}
        _gen, pub = store.vibe_models.stage(value)
        try:
            store.vibe_models.publish(pub)
        finally:
            pub.close()
        path = root / vibe_model_files.relative(pub.file_id)
        _set_times(path, mtime_s=now - 20 * 60, ctime_s=now)
        staged_paths.append(path)
        staged_ids.append(pub.file_id)

    # One fresh file (5m mtime, old ctime) must be retained.
    fresh_val = {**base, 'diagnostics': {**base['diagnostics'], 'seq': 999}}
    _fgen, fpub = store.vibe_models.stage(fresh_val)
    try:
        store.vibe_models.publish(fpub)
    finally:
        fpub.close()
    fresh_path = root / vibe_model_files.relative(fpub.file_id)
    _set_times(fresh_path, mtime_s=now - 5 * 60, ctime_s=now - 40 * 86400)

    removed = store.vibe_models.collect(now)
    assert removed >= 25
    assert not any(path.exists() for path in staged_paths)
    assert fresh_path.is_file()
    assert store.conn.execute(
        "SELECT COUNT(*) FROM collection_file_writes WHERE kind='vibe-model' AND CAST(owner_id AS INTEGER) IN ("
        + ','.join('?' for _ in staged_ids) + ')', staged_ids).fetchone()[0] == 0


def test_2227_superseded_predictions_retire_after_7_days_keeping_current_and_originals(store):
    assert vibe_history.RETAIN_SECONDS == 7 * 86400
    now = 30 * 86400.0
    pid, mids, artist, rid = evidence(store)
    with atomic_write(store):
        # pid from evidence(store) has predicted_at=1 (30 days before now) and is superseded.
        # Add an 8-day-old superseded prediction (must also retire after 7 days).
        old_sup = vibe_provenance.next_id(store.conn)
        store.conn.execute(
            'INSERT INTO predictions(id,recording_id,vibe,score,support,kind,predicted_at) '
            "VALUES (?,?,'relax',.3,1,'artist',?)", (old_sup, rid, now - 8 * 86400))
        # Add a 3-day-old superseded prediction (must be kept).
        recent_sup = vibe_provenance.next_id(store.conn)
        store.conn.execute(
            'INSERT INTO predictions(id,recording_id,vibe,score,support,kind,predicted_at) '
            "VALUES (?,?,'relax',.4,1,'artist',?)", (recent_sup, rid, now - 3 * 86400))
        # Add a 20-day-old current prediction in recording_vibes (must be kept).
        current_old = vibe_provenance.next_id(store.conn)
        store.conn.execute(
            'INSERT INTO predictions(id,recording_id,vibe,score,support,kind,predicted_at) '
            "VALUES (?,?,'relax',.7,1,'artist',?)", (current_old, rid, now - 20 * 86400))
        vibe_provenance.publish_many(store.conn, [(current_old, mids, [artist])])
        store.conn.execute(
            'INSERT INTO recording_vibes '
            '(recording_id,vibe,score,support,source,measurement_id,prediction_id,artist_key,subgenre_key,recordings,variance) '
            "VALUES (?,'relax',.7,1,'artist',NULL,?,NULL,NULL,NULL,NULL)",
            (rid, current_old))
        # Add an unknown-age prediction (must be kept).
        unknown_age = vibe_provenance.next_id(store.conn)
        store.conn.execute(
            'INSERT INTO predictions(id,recording_id,vibe,score,support,kind,predicted_at) '
            "VALUES (?,?,'relax',.5,1,'artist',NULL)", (unknown_age, rid))

    retired = store.vibe_predictions.maintain_history(now)
    assert retired == 2
    remaining_ids = {row[0] for row in store.conn.execute('SELECT id FROM predictions')}
    assert pid not in remaining_ids and old_sup not in remaining_ids
    assert {recent_sup, current_old, unknown_age} <= remaining_ids
    # Original measurements are never deleted.
    assert store.conn.execute('SELECT COUNT(*) FROM measurements').fetchone()[0] == len(mids)


def test_2227_active_fao_lease_prevents_vibe_model_receipt_deletion(store):
    from yt_playlist.core import fao

    now = time.time()
    payload = {'kind': 'joint', 'vibe': 'relax', 'weights': [0.5]}
    _, staged = store.vibe_models.stage(payload)
    try:
        store.vibe_models.publish(staged)
    finally:
        staged.close()
    identity = staged.file_id
    path = store.vibe_models.files.root / vibe_model_files.relative(identity)
    future = now + 3600

    # Active per-file FAO lease causes fao.delete() to decline: removed must stay 0 and receipt must survive.
    with fao.read(path):
        assert store.vibe_models.collect(future) == 0
        assert path.is_file()
        assert store.conn.execute(
            "SELECT 1 FROM collection_file_writes WHERE kind='vibe-model' AND owner_id=?",
            (str(identity),)).fetchone() is not None

    # Once the lease is released, collect() removes both the file and its SQL receipt.
    assert store.vibe_models.collect(future) == 1
    assert not path.exists()
    assert store.conn.execute(
        "SELECT 1 FROM collection_file_writes WHERE kind='vibe-model' AND owner_id=?",
        (str(identity),)).fetchone() is None
