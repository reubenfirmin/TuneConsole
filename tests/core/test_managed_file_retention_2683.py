"""Regression tests for #2683: indexed and batched metadata-runtime retention checks."""
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from yt_playlist.controllers.managed_file_retention import ManagedFileRetention
from yt_playlist.core import fao, file_paths
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.repos import metadata_file_writes, metadata_runtime_files


def _plan_details(conn, sql, params):
    return [row[-1] for row in conn.execute('EXPLAIN QUERY PLAN ' + sql, params).fetchall()]


def test_2683_retains_uses_indexed_probes_on_address_and_pack(store):
    loose_plan = _plan_details(
        store.conn,
        "SELECT 1 FROM collection_file_writes WHERE kind='runtime-metadata' "
        'AND file_address=? AND selected=1 AND pack_file_id IS NULL LIMIT 1',
        (1,),
    )
    pack_plan = _plan_details(
        store.conn,
        "SELECT 1 FROM collection_file_writes WHERE kind='runtime-metadata' "
        'AND pack_file_id=? AND selected=1 LIMIT 1',
        (1,),
    )
    assert any('ix_collection_file_address' in detail for detail in loose_plan)
    assert any('ix_collection_pack_file' in detail for detail in pack_plan)

    batch_loose_plan = _plan_details(
        store.conn,
        "SELECT file_address FROM collection_file_writes WHERE kind='runtime-metadata' "
        'AND file_address IN (?,?) AND selected=1 AND pack_file_id IS NULL',
        (1, 2),
    )
    batch_pack_plan = _plan_details(
        store.conn,
        "SELECT pack_file_id FROM collection_file_writes WHERE kind='runtime-metadata' "
        'AND pack_file_id IN (?,?) AND selected=1',
        (1, 2),
    )
    assert any('ix_collection_file_address' in detail for detail in batch_loose_plan)
    assert any('ix_collection_pack_file' in detail for detail in batch_pack_plan)


def test_2683_batched_metadata_retention_keeps_loose_and_pack_containers_and_drops_unselected(store, tmp_path):
    with atomic_write(store):
        loose_path = metadata_runtime_files.publish(store.conn, 'choices', (1,), 1, {'ok': 'loose'})
        packed_loose = metadata_runtime_files.publish(store.conn, 'choices', (2,), 1, {'ok': 'packed'})
        unselected_path = metadata_runtime_files.publish(store.conn, 'choices', (3,), 1, {'ok': 'old'})

    loose_id = int(loose_path.stem)
    packed_loose_id = int(packed_loose.stem)
    unselected_id = int(unselected_path.stem)

    pack_id = store.retention.managed.repository.next_pack_file_id()
    with atomic_write(store):
        store.conn.execute(
            'UPDATE collection_file_writes SET pack_file_id=?, pack_offset=0, pack_length=16 WHERE file_address=?',
            (pack_id, packed_loose_id),
        )
        store.conn.execute(
            'UPDATE collection_file_writes SET selected=0 WHERE file_address=?',
            (unselected_id,),
        )

    assert metadata_file_writes.retains(store.conn, loose_id) is True
    assert metadata_file_writes.retains(store.conn, pack_id) is True
    # The superseded loose file inside a pack container and the unselected file are no longer retained.
    assert metadata_file_writes.retains(store.conn, packed_loose_id) is False
    assert metadata_file_writes.retains(store.conn, unselected_id) is False

    retained = metadata_file_writes.retained_identities(
        store.conn, [loose_id, pack_id, packed_loose_id, unselected_id, 999999],
    )
    assert retained == {loose_id, pack_id}

    root = tmp_path / 'meta'
    pack_path = file_paths.sharded_id_path(pack_id, root=root)
    batch = [
        (root, 'metadata-runtime', loose_path, None, loose_id),
        (root, 'metadata-runtime', pack_path, None, pack_id),
        (root, 'metadata-runtime', packed_loose, None, packed_loose_id),
        (root, 'metadata-runtime', unselected_path, None, unselected_id),
        (root, 'metadata-runtime', root / 'unknown.json', None, None),
    ]
    unrequired = store.retention.managed.repository.filter_unrequired(batch)
    assert [item[4] for item in unrequired] == [packed_loose_id, unselected_id]

    removed_paths = []

    class WorkStub:
        def candidates(self, _now):
            return [(item[0], item[1], item[2], item[3]) for item in batch]

        def owner(self, _root, _domain, path):
            if path == pack_path:
                return pack_id
            if path == loose_path:
                return loose_id
            if path == packed_loose:
                return packed_loose_id
            if path == unselected_path:
                return unselected_id
            return None

        def collecting(self, _root):
            return nullcontext(True)

        def remove(self, path, _info):
            removed_paths.append(Path(path))
            return 1

    owner = ManagedFileRetention(SimpleNamespace(_managed_file_orphans=WorkStub()), store.retention.managed.repository, (), ())
    assert owner.maintain(10**9) == 2
    assert set(removed_paths) == {packed_loose, unselected_path}
