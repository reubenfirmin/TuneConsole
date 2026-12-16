"""File-owned lineage preserves exact original evidence and transaction boundaries."""
from tests.file_custody_support import export_owner, restore_owner
from tests.store_fixture_support import file_consumer_store
import hashlib
import shutil
from yt_playlist.core import sqlite as sqlite3
import json
from contextlib import closing

import pytest

from yt_playlist.core import fao
from yt_playlist.composition import vibe_provenance as owner
from yt_playlist.composition import vibe_models as vibe_model_files
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core.migrations import vibe_file_layout as upgrade
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.composition.store import Store

DAY = 86400


def test_rescoring_provenance_roundtrips_across_decimal_id_boundaries(tmp_path):
    files = owner.ProvenanceFiles(tmp_path)
    records, _originals = files.describe([(9, [1], [1]), (10, [2], [1])])
    staged, markers = files.stage_reserved([{**record, 'file_id': 1} for record in records])
    try:
        assert {marker[0] for marker in markers} == {9, 10}
    finally:
        for publication in staged:
            publication.close()


def test_target_credits_read_each_verified_pack_once_and_reject_corruption(tmp_path, monkeypatch):
    files = owner.ProvenanceFiles(tmp_path)
    records, _ = files.describe([(9, [1], [2]), (10, [1], [3])])
    record, = records
    record['file_id'] = 1
    path = tmp_path / owner.file_relative(1)
    fao.write(path, record['raw'])
    references = [dict(id=pid, provenance_file_id=1, content_digest=record['digest'].hex(),
                       byte_size=record['size'], file_status='ready') for pid in (10, 9)]
    calls = []
    read = files.read
    def capture(*args):
        calls.append(args[0])
        return read(*args)
    monkeypatch.setattr(files, 'read', capture)
    assert files.target_artists(references) == {9: [2], 10: [3]}
    assert calls == [9]
    fao.write(path, b'corrupt')
    with pytest.raises(fao.CorruptFile):
        files.target_artists(references)


def evidence(store):
    for key in ('one', 'two', 'target'):
        store.tracks.upsert_track(key, key, 'Shared', '', 100)
    recordings = [r[0] for r in store.conn.execute('SELECT id FROM recordings ORDER BY id')]
    with atomic_write(store):
        artist = store.conn.execute('SELECT id FROM artists LIMIT 1').fetchone()[0]
        mids = [store.conn.execute('INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest,measured_at) '
            "VALUES (?,'relax',.5,1,'provider_measurement',?,1)", (rid, str(rid))).lastrowid for rid in recordings[:2]]
        pid = store.conn.execute('INSERT INTO predictions(recording_id,vibe,score,support,kind,predicted_at) '
            "VALUES (?,'relax',.5,1,'artist',1)", (recordings[2],)).lastrowid
    return pid, mids, artist, recordings[2]


def shared_receipt(store, mids, artist, *, conditioning=None):
    # A historical manifest is an archive, not a reason to retain its estimator.
    rows = [{'recording': store.conn.execute('SELECT recording_id FROM measurements WHERE id=?', (mid,)).fetchone()[0],
             'measurement': mid, 'artists': [artist], 'genre': None, 'album': None,
             'source': 'provider_measurement',
             'input_digest': store.conn.execute('SELECT input_digest FROM measurements WHERE id=?', (mid,)).fetchone()[0],
             'score': .5, 'support': 1.} for mid in mids]
    value = {'format': 4, 'vibe': 'relax', 'configuration': {'retired': True},
             'inputs': rows, 'diagnostics': {}}
    generation, staged = store.vibe_models.stage(value)
    with closing(staged):
        store.vibe_models.publish(staged)
    return vibe_model_files.receipt(generation, [artist], .01, .05, conditioning=conditioning), value


@pytest.mark.parametrize('version', [1, 2])
def test_upgrade_rekeys_reserved_model_and_shared_pack_together(file_consumer_store, version):
    from yt_playlist.repos import provenance_file_writes, vibe_model_file_writes

    store, conn = file_consumer_store, file_consumer_store.conn
    pid, mids, artist, rid = evidence(store)
    manifest = {'format': version, 'vibe': 'relax', 'configuration': {}, 'inputs': [
        {'measurement': mid, 'recording': recording, 'artists': [artist], 'input_digest': digest,
         'score': .5, 'support': 1., 'version': 'retired', 'source': 'provider_measurement/retired'}
        for mid, recording, digest in conn.execute('SELECT id,recording_id,input_digest FROM measurements ORDER BY id')]}
    raw = canonical(manifest)
    generation = hashlib.sha256(raw).hexdigest()
    receipt = vibe_model_files.receipt(generation, [artist], .01, .05, conditioning={'genre': 'jazz', 'album': None})
    with atomic_write(store):
        identity = vibe_model_file_writes.reserve(conn, generation, len(raw))
        old_model = vibe_model_files.directory(conn) / vibe_model_files.relative(identity)
        fao.write(old_model, raw)
        vibe_model_file_writes.complete(conn, identity, generation, len(raw))
        conn.execute("UPDATE vibe_definitions SET joint_head=? WHERE vibe='relax'", (generation,))
        other = conn.execute("INSERT INTO predictions(recording_id,vibe,score,support,kind,predicted_at) "
                             "VALUES (?,'relax',.5,1,'artist',2)", (rid,)).lastrowid
        record, = owner.ProvenanceFiles.describe([(pid, receipt, [artist]), (other, mids, [artist])])[0]
        record['file_id'], = provenance_file_writes.reserve(conn, [record])
        old_pack = owner.directory(conn) / owner.file_relative(record['file_id'])
        fao.write(old_pack, record['raw'])
        provenance_file_writes.complete(conn, [record])
        conn.execute('UPDATE predictions SET model_generation=? WHERE id=?', (bytes.fromhex(generation), pid))
        for key, marker, length in record['markers']:
            conn.execute("UPDATE predictions SET provenance_fingerprint=?,provenance_bytes=?,"
                         "provenance_file_id=?,provenance_state='ready' WHERE id=?",
                         (marker, length, record['file_id'], key))
    with pytest.raises(MigrationError, match='original evidence'), atomic_write(store):
        conn.execute('UPDATE predictions SET provenance_fingerprint=? WHERE id=?', (b'x'*32, other))
        upgrade.install(conn, set())
    assert vibe_model_files.linked(conn, pid) == generation
    assert fao.read(old_model).bytes == raw and fao.read(old_pack).bytes == record['raw']
    obsolete = set()
    with atomic_write(store):
        upgrade.install(conn, obsolete)
        upgrade.validate(conn)
    assert obsolete == {old_model, old_pack}
    current = vibe_model_files.linked(conn, pid)
    assert current != generation
    assert conn.execute("SELECT joint_head FROM vibe_definitions WHERE vibe='relax'").fetchone()[0] == current
    assert owner.read(conn, pid) == {**receipt, 'generation': current, 'inputs': mids}
    assert owner.read(conn, other) == {'inputs': mids, 'artists': [artist]}
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    with atomic_write(store):
        upgrade.install(conn, set())
    assert vibe_model_files.linked(conn, pid) == current


def test_rebuild_failure_never_publishes_partial_references(file_consumer_store, monkeypatch):
    store, conn = file_consumer_store, file_consumer_store.conn
    pid, mids, artist, _rid = evidence(store)
    receipt, _value = shared_receipt(store, mids, artist)
    with monkeypatch.context() as failure:
        def interrupted(*args):
            assert list(owner.directory(conn).glob('by-id/*/*.json'))
            raise OSError('interrupted rebuild')
        failure.setattr(owner, 'install_receipts', interrupted)
        with pytest.raises(OSError, match='interrupted rebuild'), atomic_write(store):
            owner.publish_many(conn, [(pid, receipt, [artist])])
    assert not list(owner.directory(conn).rglob('.fao-pending-*'))
    assert not list(owner.references(conn))
    with atomic_write(store):
        owner.publish_many(conn, [(pid, receipt, [artist])])
        selected = list(owner.references(conn))
        owner.publish_many(conn, [(pid, receipt, [artist])])
        assert selected == list(owner.references(conn))
    assert owner.read(conn, pid) == {**receipt, 'inputs': mids}


def test_upgrade_keeps_current_manifest_bytes_and_only_removes_known_paths(file_consumer_store):
    store, conn = file_consumer_store, file_consumer_store.conn
    _pid, mids, artist, _rid = evidence(store)
    receipt, manifest = shared_receipt(store, mids, artist)
    generation = receipt['generation']
    root = vibe_model_files.directory(conn)
    original = root / upgrade.hash_path(generation)
    other = original.with_name('notes.json')
    fao.write(other, b'{}')
    with atomic_write(store):
        identity = store.vibe_models.repository.file_reference(generation)
        conn.execute("DELETE FROM collection_file_writes WHERE kind='vibe-model'")
        conn.execute("UPDATE vibe_definitions SET joint_head=? WHERE vibe='relax'", (generation,))
    fao.delete(root / vibe_model_files.relative(identity))
    fao.write(original, b'{}')
    with pytest.raises(fao.CorruptFile), atomic_write(store):
        upgrade.install(conn, set())
    assert not list(root.glob('by-id/*/*.json'))
    fao.write(original, canonical(manifest))
    with atomic_write(store):
        upgrade.install(conn, set())
        upgrade.validate(conn)
    assert original.exists()
    assert store.vibe_models.read(generation) == manifest
    upgrade.cleanup(conn)
    upgrade.cleanup(conn)
    assert not original.exists() and other.exists()
    assert store.vibe_models.read(generation) == manifest


@pytest.mark.parametrize('boundary', ['file', 'status'])
def test_archived_model_interruption_keeps_prior_receipt_and_pending_file(file_consumer_store, monkeypatch, boundary):
    from yt_playlist.repos import vibe_model_file_writes
    store = file_consumer_store
    pid, mids, artist, _rid = evidence(store)
    receipt, previous = shared_receipt(store, mids, artist)
    with atomic_write(store):
        owner.publish_many(store.conn, [(pid, receipt, [artist])])
    value = {**previous, 'diagnostics': {**previous['diagnostics'], 'replacement': True}}
    generation, staged = store.vibe_models.stage(value)
    with closing(sqlite3.connect(store._db_path)) as observer:
        assert observer.execute("SELECT CAST(owner_id AS INTEGER),file_status FROM collection_file_writes "
                                "WHERE kind='vibe-model' AND file_status='pending'").fetchone() == (staged.file_id, 'pending')
    assert store.vibe_models.repository.file_reference(generation) is None
    complete = vibe_model_file_writes.complete

    def interrupted_status(conn, *args):
        complete(conn, *args)
        raise OSError('status interrupted')

    try:
        with monkeypatch.context() as patch:
            if boundary == 'file':
                patch.setattr(staged, 'publish', lambda: (_ for _ in ()).throw(OSError('file interrupted')))
            else:
                patch.setattr(vibe_model_file_writes, 'complete', interrupted_status)
            with pytest.raises(OSError, match='interrupted'):
                store.vibe_models.publish(staged)
    finally:
        staged.close()
    assert owner.read(store.conn, pid) == {**receipt, 'inputs': mids}
    assert store.vibe_models.read(receipt['generation']) == previous
    assert store.conn.execute("SELECT file_status FROM collection_file_writes WHERE kind='vibe-model' "
                              "AND owner_id=?", (str(staged.file_id),)).fetchone()[0] == 'pending'
    with store.read_snapshot() as snapshot:
        generation, retry = snapshot.store.vibe_models.stage(value)
        try:
            assert snapshot.publish_ordered(lambda: store.vibe_models.publish(retry))
        finally:
            retry.close()
    assert store.vibe_models.repository.file_reference(generation) == retry.file_id
    assert store.vibe_models.read(generation) == value


def test_native_model_same_digest_replacement_keeps_pinned_ids_and_exact_backup(file_consumer_store, tmp_path):
    store = file_consumer_store
    pid, mids, artist, rid = evidence(store)
    receipt, value = shared_receipt(store, mids, artist)
    with atomic_write(store):
        owner.publish_many(store.conn, [(pid, receipt, [artist])])
        store.conn.execute('INSERT INTO recording_vibes '
            '(recording_id,vibe,score,support,source,measurement_id,prediction_id,subgenre_key,recordings,variance) '
            "VALUES (?,'relax',.5,1,'artist',NULL,?,NULL,NULL,NULL)",
            (rid, pid))
    generation, first = store.vibe_models.stage(value)
    try:
        store.vibe_models.publish(first)
    finally:
        first.close()
    with store.read_snapshot() as snapshot:
        reader = snapshot.store
        old_id = reader.vibe_models.repository.file_reference(generation)
        assert old_id == first.file_id
        generation, second = store.vibe_models.stage(value)
        try:
            store.vibe_models.publish(second)
        finally:
            second.close()
        assert second.file_id != first.file_id
        assert reader.vibe_models.repository.file_reference(generation) == old_id
        assert reader.vibe_models.read(generation) == value
        assert store.vibe_models.collect(10**10, limit=128) == 0
    expected = {path: (fao.read(path).bytes, fao.read(path).info.ctime_ns)
                for path in vibe_model_files.references(store.conn)}
    assert list(expected) == [vibe_model_files.directory(store.conn) / vibe_model_files.relative(second.file_id)]
    manifest = export_owner(store.conn, vibe_model_files, tmp_path / 'native-model-backup')
    shutil.rmtree(vibe_model_files.directory(store.conn))
    restore_owner(store.conn, 'vibe-models', vibe_model_files, manifest)
    assert {path: (fao.read(path).bytes, fao.read(path).info.ctime_ns)
            for path in vibe_model_files.references(store.conn)} == expected
    assert store.vibe_models.read(generation) == value


def test_batch_read_preserves_mixed_lineage_and_bounds_schema_and_file_reads(store, monkeypatch):
    unarchived, mids, artist, rid = evidence(store)
    ready = unarchived + 1
    other_chunk = (ready // owner.CHUNK_ROWS + 1) * owner.CHUNK_ROWS + 1
    expired = other_chunk + 1
    with atomic_write(store):
        for pid in (ready, other_chunk, expired):
            store.conn.execute('INSERT INTO predictions(id,recording_id,vibe,score,support,kind,predicted_at) '
                "VALUES (?,?,'relax',.5,1,'artist',1)", (pid,rid))
        owner.publish_many(store.conn, [(pid,mids,[artist]) for pid in (ready,other_chunk,expired)])
        store.conn.execute("UPDATE predictions SET provenance_state='expired' WHERE id=?", (expired,))
    available, chunk = owner.available, owner._chunk
    checks, reads = [], []
    def installed(conn):
        checks.append(True)
        return available(conn)
    def load(conn, pid, file_id):
        reads.append(pid // owner.CHUNK_ROWS)
        return chunk(conn, pid, file_id)
    monkeypatch.setattr(owner, 'available', installed)
    monkeypatch.setattr(owner, '_chunk', load)
    expected = {'inputs': mids, 'artists': [artist]}
    with store.read_view() as reader:
        assert list(owner.read_many(reader.conn, [unarchived, ready, other_chunk, expired, expired+1])) == [
            (unarchived, {'inputs': [], 'artists': []}), (ready, expected), (other_chunk, expected),
            (expired, None), (expired+1, None)]
    assert not checks
    assert reads == [ready // owner.CHUNK_ROWS, other_chunk // owner.CHUNK_ROWS]
    identity, = store.conn.execute('SELECT provenance_file_id FROM predictions WHERE id=?', (other_chunk,)).fetchone()
    fao.write(owner.directory(store.conn) / owner.file_relative(identity), b'corrupt format')
    with store.read_view() as reader, pytest.raises(fao.CorruptFile):
        list(owner.read_many(reader.conn, [ready,other_chunk]))


def test_describing_new_provenance_keeps_every_root_without_writes(store):
    pid, mids, artist, _rid = evidence(store)
    with atomic_write(store):
        store.conn.execute('UPDATE measurements SET used_by_model=1 WHERE id=?', (mids[0],))
    # New measurements are allocated by the planner before either those rows
    # or their roots are committed. Keep both kinds across several SQL pages.
    allocated = list(range(max(mids) + 1, max(mids) + 260))
    inputs = mids + allocated
    records, roots = owner.ProvenanceFiles.describe([(pid, inputs + mids, [artist])])
    assert roots == inputs
    assert records[0]['markers'][0][:2] == (pid, owner.fingerprint(inputs))
    assert [row[0] for row in store.conn.execute(
        'SELECT id FROM measurements WHERE used_by_model=1')] == mids[:1]
    assert not list(owner.directory(store.conn).rglob('*.json'))


@pytest.mark.parametrize('shared_model', [False, True, 'conditioned'])
def test_current_protection_expiry_snapshot_and_independent_restore(store, tmp_path, shared_model):
    pid, mids, artist, rid = evidence(store)
    inputs, expected = mids, {'inputs': mids, 'artists': [artist]}
    conditioning = {'genre': None, 'album': '42'} if shared_model == 'conditioned' else None
    if shared_model:
        inputs, value = shared_receipt(store, mids, artist, conditioning=conditioning)
        expected = {**inputs, 'inputs': mids}
    with atomic_write(store):
        owner.publish_many(store.conn, [(pid, inputs, [artist])])
        store.conn.execute('INSERT INTO recording_vibes '
            '(recording_id,vibe,score,support,source,measurement_id,prediction_id,subgenre_key,recordings,variance) '
            "VALUES (?,'relax',.5,1,'artist',NULL,?,NULL,NULL,NULL)",
                           (rid, pid))
    assert store.retention.maintain_prediction_provenance(40 * DAY) == 0
    if shared_model:
        identity = store.vibe_models.repository.file_reference(inputs['generation'])
        model_path = vibe_model_files.directory(store.conn) / vibe_model_files.relative(identity)
        collection_at = fao.read(model_path).info.ctime_ns / 1e9 + 40 * DAY
        assert vibe_model_files.collect(store.conn, collection_at) == 0
        assert model_path.exists()
        # A physically damaged required model is an error; exact verified bytes
        # can repair it without changing any calculation's immutable identity.
        fao.write(model_path, b'broken model')
        with pytest.raises(fao.CorruptFile):
            owner.read(store.conn, pid)
        repaired, _value = shared_receipt(store, mids, artist, conditioning=conditioning)
        assert repaired == inputs
        identity = store.vibe_models.repository.file_reference(inputs['generation'])
        model_path = vibe_model_files.directory(store.conn) / vibe_model_files.relative(identity)
        assert owner.read(store.conn, pid) == expected
    assert store.vibe_predictions.maintain_history(200 * DAY, 128) == 0
    with atomic_write(store):
        store.conn.execute('DELETE FROM recording_vibes WHERE recording_id=?', (rid,))
    with store.read_view(pinned=True) as reader:
        assert owner.read(reader.conn, pid)['inputs'] == mids
        assert store.retention.maintain_prediction_provenance(40 * DAY) == 1
        assert owner.read(reader.conn, pid)['inputs'] == mids
        assert store.vibe_predictions.maintain_history(200 * DAY, 128) == 0
        assert store.conn.execute('SELECT 1 FROM predictions WHERE id=?', (pid,)).fetchone()
        if shared_model:
            assert vibe_model_files.collect(store.conn, collection_at) == 0
            assert model_path.exists()  # The SQL snapshot pins its old ready ref.
    assert owner.read(store.conn, pid) is None
    identity, = store.conn.execute('SELECT provenance_file_id FROM predictions WHERE id=?', (pid,)).fetchone()
    pack = owner.directory(store.conn) / owner.file_relative(identity)
    for _ in range(4):
        store.vibe_predictions.collect_provenance(fao.read(pack).info.mtime_ns / 1e9 + 40 * DAY)
        if not pack.exists():
            break
    assert not pack.exists()
    assert store.vibe_predictions.maintain_history(200 * DAY, 128) == 1
    assert owner.read(store.conn, pid) is None
    assert store.conn.execute('SELECT count(*) FROM measurements').fetchone()[0] == len(mids)

    with atomic_write(store):
        new_pid = owner.next_id(store.conn)
        store.conn.execute('INSERT INTO predictions(id,recording_id,vibe,score,support,kind,predicted_at) '
            "VALUES (?,?,'relax',.5,1,'artist',2)", (new_pid, rid))
        owner.publish_many(store.conn, [(new_pid, inputs, [artist])])
        store.conn.execute('INSERT INTO recording_vibes '
            '(recording_id,vibe,score,support,source,measurement_id,prediction_id,subgenre_key,recordings,variance) '
            "VALUES (?,'relax',.5,1,'artist',NULL,?,NULL,NULL,NULL)",
            (rid, new_pid))
    if shared_model:
        orphan = {**value, 'diagnostics': {**value['diagnostics'], 'unpublished': True}}
        _generation, staged = store.vibe_models.stage(orphan)
        with closing(staged):
            store.vibe_models.publish(staged)
        orphan_path = vibe_model_files.directory(store.conn) / vibe_model_files.relative(staged.file_id)
        collection_at = fao.read(orphan_path).info.ctime_ns / 1e9 + 40 * DAY
        with store.read_view():
            assert vibe_model_files.collect(store.conn, collection_at) == 0
            assert orphan_path.exists()
        # Both the damaged copy and the unused model are unreferenced.
        assert sum(vibe_model_files.collect(store.conn, collection_at) for _ in range(4)) == 2
        assert not orphan_path.exists() and model_path.exists()
        assert vibe_model_files.linked(store.conn, new_pid) == inputs['generation']
    manifest = export_owner(store.conn, owner, tmp_path / 'saved')
    models = export_owner(store.conn, vibe_model_files, tmp_path / 'saved-models') if shared_model else None
    copied = Store(tmp_path / 'restored.db')
    try:
        store.conn.backup(copied.conn)
        shutil.rmtree(owner.directory(store.conn))
        if shared_model:
            shutil.rmtree(vibe_model_files.directory(store.conn))
        restore_owner(copied.conn, 'vibe-provenance', owner, manifest)
        if shared_model:
            with pytest.raises(fao.CorruptFile, match='missing'):
                owner.read(copied.conn, new_pid)
            restore_owner(copied.conn, 'vibe-models', vibe_model_files, models)
        assert owner.read(copied.conn, new_pid) == expected
        assert not copied.conn.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        copied.conn.close()


def test_heuristic_replaces_old_estimate_without_destroying_historical_receipt(store):
    legacy_pid, mids, artist, rid = evidence(store)
    legacy_receipt, _value = shared_receipt(store, mids, artist)
    with atomic_write(store):
        owner.publish_many(store.conn, [(legacy_pid, legacy_receipt, [artist])])
    key = store.tracks.identity_key_for_video('target')
    track = {'evidence': None, 'artist': [artist], 'genre': None}
    fit = {'score': .5, 'support': .5, 'source': 'artist', 'recordings': 2,
           'variance': .04, 'inputs': {'one': mids[0], 'two': mids[1]}}

    def publish():
        resolved = {key: {'relax': fit}}
        with store.read_snapshot() as snapshot:
            prepared = snapshot.store.vibe_predictions.prepare_publication({key: track}, resolved, [], 10)
            try:
                assert snapshot.publish_ordered(lambda: store.vibe_predictions.publish_prepared(prepared))
            finally:
                prepared.close()
        return store.conn.execute("SELECT prediction_id,score,support,variance FROM recording_vibes "
                                  "WHERE recording_id=? AND vibe='relax'", (rid,)).fetchone()

    first = publish()
    assert tuple(first)[1:] == (.5, .5, .04)
    assert first[0] != legacy_pid
    assert publish()[0] == first[0]
    assert owner.read(store.conn, first[0]) == {'inputs': mids, 'artists': [artist]}
    assert store.conn.execute('SELECT model_generation FROM predictions WHERE id=?',
                              (first[0],)).fetchone()[0] is None
    assert owner.read(store.conn, legacy_pid) == {**legacy_receipt, 'inputs': mids}


def test_original_subject_validation_and_ids_survive_retirement(store):
    pid, mids, artist, rid = evidence(store)
    with pytest.raises(ValueError, match='distinct original'), atomic_write(store):
        wrong = store.conn.execute(
            "INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest) "
            "SELECT recording_id,'release',score,support,source,input_digest FROM measurements WHERE id=?",
            (mids[0],)).lastrowid
        owner.publish_many(store.conn, [(pid, [wrong], [artist])])
    with pytest.raises(ValueError, match='distinct original'), atomic_write(store):
        duplicate = store.conn.execute('INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest) '
            "SELECT recording_id,vibe,score,support,source,input_digest FROM measurements WHERE id=?",
            (mids[0],)).lastrowid
        owner.publish_many(store.conn, [(pid, [mids[0], duplicate], [artist])])
    with atomic_write(store):
        for at in (None, 200 * DAY):
            store.conn.execute('INSERT INTO predictions(recording_id,vibe,score,support,kind,predicted_at) '
                "VALUES (?,'relax',.5,1,'artist',?)", (rid, at))
    highwater = owner.next_id(store.conn)
    assert store.vibe_predictions.maintain_history(200 * DAY, limit=1) == 1
    # A new invocation resumes the persisted page and keeps unknown/recent ages.
    for _ in range(3):
        assert store.vibe_predictions.maintain_history(200 * DAY, limit=1) == 0
    assert store.conn.execute('SELECT count(*) FROM predictions').fetchone()[0] == 2
    assert store.conn.execute('SELECT count(*) FROM measurements').fetchone()[0] == len(mids)
    assert owner.read(store.conn, pid) is None
    assert owner.next_id(store.conn) > pid
    assert owner.next_id(store.conn) == highwater


def test_periodic_preparation_stages_off_lock_and_rejects_stale_allocation(store,monkeypatch):
    _pid,mids,artist,rid = evidence(store)
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?',(rid,)).fetchone()[0]
    tracks = {key:{'evidence':None,'artist':[artist],'genre':None}}
    resolved = {key:{'relax':{'source':'artist','score':.5,'support':1.,
                                  'inputs':{'one':mids[0],'two':mids[1]}}}}
    expected = {'inputs': mids, 'artists': [artist]}
    original = fao.prepare
    calls = []
    def stage(*args,**kwargs):
        assert not store._lock.held_by_current_thread
        calls.append(args[0])
        return original(*args,**kwargs)
    monkeypatch.setattr(fao,'prepare',stage)
    with store.read_snapshot() as snapshot:
        with closing(snapshot.store.vibe_predictions.prepare_publication(tracks,resolved,set(),5)) as plan:
            with atomic_write(store):
                store.conn.execute('INSERT INTO predictions(recording_id,vibe,score,support,kind,predicted_at) '
                    "VALUES (?,'relax',.5,1,'artist',4)",(rid,))
            assert not snapshot.publish_ordered(lambda:store.vibe_predictions.publish_prepared(plan), validate_inputs=True)
    assert calls
    assert not list(owner.directory(store.conn).rglob('.fao-pending-*'))
    with store.read_snapshot() as snapshot:
        with closing(snapshot.store.vibe_predictions.prepare_publication(tracks,resolved,set(),6)) as plan:
            monkeypatch.setattr(fao,'prepare',lambda *a,**k: pytest.fail('Compression under SQL publication'))
            assert snapshot.publish_ordered(lambda:store.vibe_predictions.publish_prepared(plan))
    current = store.conn.execute('SELECT prediction_id FROM recording_vibes WHERE recording_id=?',(rid,)).fetchone()[0]
    assert owner.read(store.conn,current)==expected
    with store.read_snapshot() as snapshot:
        with closing(snapshot.store.vibe_predictions.prepare_publication(tracks,resolved,set(),7)) as plan:
            assert not plan.staged and not plan.predictions
            assert snapshot.publish_ordered(lambda:store.vibe_predictions.publish_prepared(plan))
    assert store.conn.execute('SELECT prediction_id FROM recording_vibes WHERE recording_id=?',(rid,)).fetchone()[0]==current
