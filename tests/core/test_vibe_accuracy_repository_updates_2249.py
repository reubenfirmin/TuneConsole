"""Complete Vibe input transactions own one accuracy notification."""
from contextlib import closing
from dataclasses import replace
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.genre_catalog_support import bound_catalog
from tests.core.predecessor_catalog import seed_entry
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.core.migrations import remove_vibe_accuracy_triggers as upgrade
from yt_playlist.repos.vibe_predictions import RETAIN_SECONDS
from yt_playlist.core.vibe_publication import PreparedVibes
from yt_playlist.repos import vibe_model_queries
from yt_playlist.repos.managed_file_retention import ManagedFileRetentionRepo
from yt_playlist.repos.vibe_models import VibeModelsRepo


def revision(store):
    return store.conn.execute('SELECT accuracy_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0]


def recording(store):
    store.tracks.upsert_track('accuracy-owner', 'Accuracy owner', 'Artist')
    return store.tracks.recording_for_source('accuracy-owner')


def publication(store, rid, *, count=1, source='audio_measurement', forecast=10., predictions=True):
    mid = store.conn.execute('SELECT coalesce(max(id),0)+1 FROM measurements').fetchone()[0]
    pid = store.conn.execute('SELECT coalesce(max(id),0)+1 FROM predictions').fetchone()[0]
    plan = PreparedVibes([], [], [], [], [], set())
    plan.measurements = [(mid+i, rid, 'relax', .7, 1., source, f'owner-{mid+i}', 20.) for i in range(count)]
    if predictions:
        plan.predictions = [(pid+i, rid, 'relax', .4, 1., None, 'artist', forecast) for i in range(count)]
        plan.markers = [(pid+i, b'a'*32, 1, None) for i in range(count)]
    return plan


def snapshot(conn):
    return {table: list(map(tuple, conn.execute(f'SELECT * FROM {table} ORDER BY 1')))
            for table in ('measurements', 'predictions', 'recording_vibes', 'collection_file_writes', 'rec_vibe_pending')}


def test_cutover_preserves_inputs_and_rolls_back_interrupted_removal(tmp_path, monkeypatch):
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:313])
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'upgrade312.db')
    with closing(store.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:312])
            migrate(conn)
            store.init_schema()
        entry = seed_entry(conn, 'accuracy-owner', 'Accuracy owner', 'Artist')
        rid = conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry,)).fetchone()[0]
        # Seed the C312 format directly; current repositories target the
        # destination schema, including columns added after this cutover.
        with conn.atomic():
            conn.execute('INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest,measured_at) '
                         "VALUES (?,'relax',.7,1,'audio_measurement','owner-1',20)", (rid,))
            conn.execute('INSERT INTO predictions(recording_id,vibe,score,support,kind,predicted_at,'
                         'provenance_fingerprint,provenance_bytes,provenance_state) '
                         "VALUES (?,'relax',.4,1,'artist',10,?,1,'ready')", (rid, b'a'*32))
        VibeModelsRepo(store).reserve_file('a'*64, 50)
        before = snapshot(conn)
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        triggers = dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'"))
        change = regular.CHANGES[312]

        def interrupted(connection, context):
            change.apply(connection, context)
            raise RuntimeError('interrupted removal')

        with monkeypatch.context() as failure:
            failure.setattr(regular, 'CHANGES', (*regular.CHANGES[:312], replace(change, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted removal'):
                migrate(conn)
        assert dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'")) == triggers
        migrate(conn)
        remaining = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        assert set(triggers) - remaining == set(upgrade.NAMES)
        assert (len(triggers), len(remaining)) == (292, 283)
        assert snapshot(conn) == before
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:-1] == history
        store.init_schema()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('source,forecast,predictions,expected', [
    ('audio_measurement', 10., True, 1), ('audio_measurement', None, False, 1),
    ('provider_measurement', 10., True, 1), ('provider_measurement', None, True, 0),
    ('provider_measurement', None, False, 0),
])
def test_bulk_publication_marks_only_accuracy_inputs(store, source, forecast, predictions, expected):
    rid = recording(store)
    plan = publication(store, rid, count=128, source=source, forecast=forecast, predictions=predictions)
    before = revision(store)
    store.vibe_predictions.repository.publish_prepared(plan)
    assert revision(store) == before + expected
    assert store.conn.execute('SELECT count(*) FROM measurements').fetchone()[0] == 128
    before = revision(store)
    store.vibe_predictions.repository.publish_prepared(PreparedVibes([], [], [], [], [], set()))
    assert revision(store) == before


def test_failed_publication_rolls_back_inputs_and_notification(store):
    plan = publication(store, recording(store), count=2)
    plan.predictions[-1] = (*plan.predictions[-1][:4], 2., *plan.predictions[-1][5:])
    before = snapshot(store.conn)
    with pytest.raises(sqlite3.IntegrityError):
        store.vibe_predictions.repository.publish_prepared(plan)
    assert snapshot(store.conn) == before


def test_history_retirement_skips_current_and_undated_and_marks_once(store):
    rid = recording(store)
    with store.conn.atomic():
        pids = [store.conn.execute("INSERT INTO predictions(recording_id,vibe,score,support,kind,predicted_at,"
            "provenance_fingerprint,provenance_bytes,provenance_state) "
            "VALUES (?,'relax',.4,1,'artist',?,?,1,'ready')", (rid, at, b'a'*32)).lastrowid
            for at in (1., 2., 3., None)]
        store.conn.execute('INSERT INTO recording_vibes(recording_id,vibe,score,support,source,prediction_id) '
            "VALUES (?,'relax',.4,1,'artist',?)", (rid, pids[1]))
    before = revision(store)
    assert store.vibe_predictions.repository.retire_history(RETAIN_SECONDS+100, 0) == (2, 0)
    assert revision(store) == before + 1
    assert {r[0] for r in store.conn.execute('SELECT id FROM predictions')} == {pids[1], pids[3]}
    assert store.vibe_predictions.repository.retire_history(RETAIN_SECONDS+100, 0) == (0, 0)
    assert revision(store) == before + 1


def test_file_reservation_completion_and_bulk_deletion_mark_their_commits(store):
    repo = VibeModelsRepo(store)
    before = revision(store)
    ids = [repo.reserve_file('a'*64, 50), repo.reserve_file('b'*64, 50)]
    assert revision(store) == before + 2
    with pytest.raises(ValueError):
        repo.complete_file(ids[0], 'b'*64, 50)
    assert revision(store) == before + 2
    repo.complete_file(ids[0], 'a'*64, 50)
    assert revision(store) == before + 3
    assert repo.delete_files([*ids, *ids, -1, True]) == 2
    assert revision(store) == before + 4
    assert repo.delete_files(ids) == 0
    assert repo.delete_files([]) == 0
    assert revision(store) == before + 4


def test_pending_cleanup_marks_only_deleted_model_receipts(store):
    repo, retention = VibeModelsRepo(store), ManagedFileRetentionRepo(store)
    pending = [repo.reserve_file('a'*64, 50), repo.reserve_file('b'*64, 50)]
    ready = repo.reserve_file('c'*64, 50)
    repo.complete_file(ready, 'c'*64, 50)
    with store.conn.atomic():
        other = store.conn.execute('INSERT INTO collection_file_writes '
            '(kind,owner_id,content_digest,byte_size,file_status) '
            "VALUES ('prediction-provenance','999',?,50,'pending') RETURNING id", ('d'*64,)).fetchone()[0]
    model_ids = [r[0] for r in store.conn.execute("SELECT id FROM collection_file_writes "
        "WHERE kind='vibe-model' AND file_status='pending'")]
    ready_id = store.conn.execute("SELECT id FROM collection_file_writes WHERE kind='vibe-model' "
        "AND CAST(owner_id AS INTEGER)=?", (ready,)).fetchone()[0]
    before = revision(store)
    assert retention.delete_pending_receipts([other]) == 1
    assert revision(store) == before
    assert retention.delete_pending_receipts([*model_ids, *model_ids, ready_id, other]) == len(pending)
    assert revision(store) == before + 1
    assert retention.delete_pending_receipts([*model_ids, ready_id]) == 0
    assert revision(store) == before + 1
    assert repo.file_reference('c'*64) == ready


@pytest.mark.parametrize('changed', [False, True])
def test_receipt_rebuild_marks_only_changed_generations_and_not_replay(store, changed):
    rid = recording(store)
    with store.conn.atomic():
        pids = [store.conn.execute('INSERT INTO predictions '
            '(recording_id,vibe,score,support,kind,predicted_at,model_generation) '
            "VALUES (?,'relax',.4,1,'artist',NULL,?)", (rid, None if changed else b'a'*32)).lastrowid
            for _ in range(3)]
    markers = [(pid, b'b'*32, 10, None) for pid in pids]
    before = revision(store)
    with store.conn.atomic():
        vibe_model_queries.install_receipts(store.conn, [(pid, b'a'*32) for pid in pids], [], iter(markers))
    assert revision(store) == before + changed
    with store.conn.atomic():
        vibe_model_queries.install_receipts(store.conn, [(pid, b'a'*32) for pid in pids], [], markers)
    assert revision(store) == before + changed


@pytest.mark.parametrize('operation', ['publish', 'retire', 'reserve', 'complete', 'delete', 'pending', 'receipts'])
def test_notification_failure_rolls_back_the_complete_operation(store, monkeypatch, operation):
    rid = recording(store)
    repo = VibeModelsRepo(store)
    identity = repo.reserve_file('a'*64, 50)
    with store.conn.atomic():
        pid = store.conn.execute('INSERT INTO predictions(recording_id,vibe,score,support,kind,predicted_at) '
            "VALUES (?,'relax',.4,1,'artist',1)", (rid,)).lastrowid
    pending = store.conn.execute("SELECT id FROM collection_file_writes WHERE kind='vibe-model'").fetchone()[0]
    before = snapshot(store.conn)

    def fail(conn):
        conn.execute('UPDATE rec_vibe_pending SET accuracy_revision=accuracy_revision+1 WHERE position=0')
        raise RuntimeError('notification interrupted')

    monkeypatch.setattr(vibe_model_queries, 'accuracy_changed', fail)
    with pytest.raises(RuntimeError, match='notification interrupted'):
        if operation == 'publish':
            store.vibe_predictions.repository.publish_prepared(publication(store, rid))
        elif operation == 'retire':
            store.vibe_predictions.repository.retire_history(RETAIN_SECONDS+100, 0)
        elif operation == 'reserve':
            repo.reserve_file('b'*64, 50)
        elif operation == 'complete':
            repo.complete_file(identity, 'a'*64, 50)
        elif operation == 'delete':
            repo.delete_files([identity])
        elif operation == 'pending':
            ManagedFileRetentionRepo(store).delete_pending_receipts([pending])
        else:
            with store.conn.atomic():
                vibe_model_queries.install_receipts(store.conn, [(pid, b'a'*32)], [], [(pid, b'b'*32, 10, None)])
    assert snapshot(store.conn) == before


def test_accuracy_notification_requires_a_transaction(store):
    with pytest.raises(RuntimeError, match='outer transaction'):
        vibe_model_queries.accuracy_changed(store.conn)
