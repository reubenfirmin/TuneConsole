"""Focused regression checks for #2229 (retired domain dirs and compaction remnants)."""
from pathlib import Path
import time

import pytest

from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema
from yt_playlist.core import file_collection
from yt_playlist.core.managed_file_candidates import prune_retired_tree


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """Retention tests do not construct the web application."""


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
