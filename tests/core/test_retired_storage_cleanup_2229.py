"""Focused regression checks for #2229 (retired domain dirs and compaction remnants)."""
from pathlib import Path
import time

import pytest

from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema
from yt_playlist.core import fao, file_collection
from yt_playlist.repos import metadata_runtime_files
from yt_playlist.repos.managed_file_candidates import Orphans, prune_retired_tree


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


def test_2229_retired_dirs_and_compaction_remnants_removed_without_following_symlinks(store):
    db = Path(store._db_path).resolve()
    parent = db.parent

    # Live domain directory that a compaction staging dir symlinks to — must remain untouched!
    live_recs = db.with_name(db.name + '.recommendations')
    live_file = live_recs / 'by-id' / '01' / '1.json'
    live_file.parent.mkdir(parents=True, exist_ok=True)
    live_file.write_bytes(b'live-recommendation')

    # Active undo-locks directory — must remain untouched!
    undo_locks = parent / 'undo-locks'
    undo_locks.mkdir(exist_ok=True)
    undo_lock = undo_locks / 'keep.lock'
    undo_lock.write_bytes(b'')

    # Seed retired ownerless directories.
    retired_dirs = [
        db.with_name(db.name + '.groups'),
        db.with_name(db.name + '.policies'),
        db.with_name(db.name + '.policy-history'),
        db.with_name(db.name + '.metadata'),
        db.with_name(db.name + '.archives'),
        db.with_name(db.name + '.legacy-journals'),
        db.with_name(db.name + '.playback-feedback.sqlite3.observations'),
    ]
    for directory in retired_dirs:
        nested = directory / 'by-id' / 'ab'
        nested.mkdir(parents=True, exist_ok=True)
        (nested / '42.json').write_bytes(b'retired')
        (directory / '.readers.lock').write_bytes(b'')

    # Seed compaction staging dir with original.db + symlink to live_recs!
    staging = parent / f'.{db.name}.compaction-deadbeef'
    staging.mkdir()
    (staging / 'original.db').write_bytes(b'old-sqlite-copy')
    (staging / (db.name + '.recommendations')).symlink_to(live_recs)

    # Seed retired single-file remnants.
    remnant_files = [
        db.with_name(db.name + '.compaction.json'),
        db.with_name(db.name + '.compaction.lock'),
        db.with_name(db.name + '.handles.lock'),
        db.with_name(db.name + '.playback-feedback.sqlite3.lock'),
        parent / 'ppr_shadow_log.jsonl',
    ]
    for path in remnant_files:
        path.write_bytes(b'remnant')

    # Respect .readers.lock on a retired directory if held by a live reader.
    groups_dir = retired_dirs[0]
    with file_collection.retained_reader(groups_dir):
        store.retention.maintain_managed_files(time.time())
        assert groups_dir.is_dir()
        assert (groups_dir / 'by-id' / 'ab' / '42.json').is_file()

    # Once reader releases, everything retired is removed cleanly.
    store.retention.maintain_managed_files(time.time())
    assert not store.retention.managed_pending()
    for directory in retired_dirs:
        assert not directory.exists(), f'Retired directory survived: {directory}'
    assert not staging.exists()
    for path in remnant_files:
        assert not path.exists(), f'Retired remnant survived: {path}'

    # Live directory targeted by staging symlink and undo-locks are completely untouched!
    assert live_file.read_bytes() == b'live-recommendation'
    assert undo_lock.exists()


def test_2229_prune_retired_tree_is_bounded_and_completes_across_chunks(tmp_path):
    root = tmp_path / 'retired'
    for shard in ('00', '01'):
        d = root / 'by-id' / shard
        d.mkdir(parents=True)
        for index in range(15):
            (d / f'{index}.json').write_bytes(b'x')

    removed1, complete1 = prune_retired_tree(root, budget=10)
    assert removed1 == 10 and not complete1 and root.exists()
    removed2, complete2 = prune_retired_tree(root, budget=100)
    assert removed2 == 20 and complete2 and not root.exists()


def test_retention_reclaims_only_vacant_metadata_directories(store):
    root = metadata_runtime_files.directory(store.conn)
    vacant = root / 'alternatives' / '01' / '1' / '2'
    busy = root / 'native' / '02' / '2'
    interrupted = root / 'choices' / '03' / '3'
    current = root / 'by-id' / '04'
    idle = root / 'by-id' / '05'
    for folder in (vacant, busy, interrupted, current, idle):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / '.fao.lock').touch()
    (interrupted / '1.json').write_bytes(b'unconverted')
    (current / '4.json').write_bytes(b'current')
    (root / 'conflicts').symlink_to(idle, target_is_directory=True)
    (root / 'choices' / '06').symlink_to(idle, target_is_directory=True)
    (root / 'history').mkdir()
    (root / 'history' / '.fao.lock').write_bytes(b'unknown')

    with (busy / '.fao.lock').open('r+b') as stream:
        unlock = fao._try_file_lock(stream, exclusive=True)
        assert unlock
        try:
            store.retention.maintain_managed_files(time.time())
            assert not (root / 'alternatives').exists()
            assert (busy / '.fao.lock').exists()
        finally:
            unlock()
    store.retention.maintain_managed_files(time.time())
    assert not (root / 'native').exists()
    assert (root / 'conflicts').is_symlink()
    assert (root / 'choices' / '06').is_symlink()
    assert (idle / '.fao.lock').exists()
    assert (root / 'history' / '.fao.lock').read_bytes() == b'unknown'
    assert (interrupted / '1.json').read_bytes() == b'unconverted'
    assert (interrupted / '.fao.lock').exists()
    assert (current / '4.json').read_bytes() == b'current'
    assert (current / '.fao.lock').exists()


def test_retired_metadata_work_resumes_within_the_existing_scan_budget(tmp_path):
    root = tmp_path / 'state.db.metadata-runtime'
    shard = root / 'native' / '01'
    for index in range(10):
        folder = shard / str(index)
        folder.mkdir(parents=True)
        (folder / '.fao.lock').touch()
    work = Orphans([(root, 'metadata-runtime')])
    try:
        for remaining in (7, 4, 1):
            assert not list(work.candidates(time.time(), limit=3))
            assert len(list(shard.iterdir())) == remaining
        assert not list(work.candidates(time.time(), limit=3))
        assert not (root / 'native').exists()
    finally:
        work.close()
