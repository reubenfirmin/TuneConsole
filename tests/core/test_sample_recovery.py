"""Captured measurements retain exact usable input without the producer tree."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time

import pytest

from tests.test_audio_vibes import sample
from tests.store_fixture_support import file_consumer_store, without_query_timing
from yt_playlist.core import fao
from yt_playlist.repos import sample_files
from yt_playlist.core.sqlite_lifecycle import coordinate_updates
from yt_playlist.composition.store import Store


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.mark.parametrize('failure', ['file', 'status'])
def test_interrupted_sample_commits_its_id_before_file_and_finishes_an_identical_retry_after_restart(
        file_consumer_store, monkeypatch, failure):
    store = file_consumer_store
    value = sample()
    owner, method = ((store.audio_vibes.sample_files, 'publish_reserved') if failure == 'file' else
                     (store.audio_vibes.repository, 'complete_sample'))

    def interrupted(*args):
        raise OSError('sample interruption')

    with monkeypatch.context() as patch:
        patch.setattr(owner, method, interrupted)
        with pytest.raises(OSError, match='sample interruption'):
            store.audio_vibes.save_sample(value, 10)
    with closing(sqlite3.connect(store._db_path)) as observer:
        observer.row_factory = sqlite3.Row
        pending = dict(observer.execute('SELECT * FROM sample_attributes').fetchone())
    assert pending['id'] == value['id'] and pending['file_status'] == 'pending'
    assert Path(pending['filename']).stem == value['id']
    assert Path(pending['filename']).exists() is (failure == 'status')
    assert not store.audio_vibes.samples(value['run_id'])
    assert not store.audio_vibes.sample_receipts(value['run_id'])
    assert not store.audio_vibes.repository.sample_facts(value['run_id'])

    restarted = Store(store._db_path)
    try:
        restarted.init_schema()
        restarted.audio_vibes.save_sample(value, 20)
        assert restarted.audio_vibes.samples(value['run_id']) == [value]
        assert restarted.audio_vibes.sample_receipts(value['run_id']) == [
            dict(id=value['id'], point=value['point'])]
        retained = restarted.conn.execute('SELECT * FROM sample_attributes').fetchone()
        assert retained['file_status'] == 'ready' and retained['captured_at'] == 10
        assert retained['filename'] == pending['filename']
        assert fao.read(retained['filename']).bytes == sample_files.canonical(value)
        assert not restarted.conn.execute('PRAGMA foreign_key_check').fetchone()
    finally:
        restarted.conn.close()


def test_installed_hash_named_sample_keeps_reading_and_retrying_beside_new_id_named_samples(
        file_consumer_store):
    store = file_consumer_store
    old = sample()
    store.audio_vibes.save_sample(old, 10)
    filename = sample_files.publish(sample_files.directory(store.conn), old)
    with store.conn.atomic():
        with coordinate_updates(store.conn, ['sample_attributes']):
            store.conn.execute('UPDATE sample_attributes SET filename=?,content_digest=NULL WHERE id=?',
                               (filename, old['id']))
    original = Path(filename).read_bytes()
    store.init_schema()
    assert Path(filename).read_bytes() == original
    assert store.audio_vibes.samples(old['run_id']) == [old]
    store.audio_vibes.save_sample(old, 20)
    newer = sample()
    store.audio_vibes.save_sample(newer, 30)
    references = {row['id']: dict(row) for row in store.conn.execute('SELECT * FROM sample_attributes')}
    assert references[old['id']]['filename'] == filename
    assert Path(references[newer['id']]['filename']).stem == newer['id']
    assert store.audio_vibes.samples(newer['run_id']) == [newer]


def test_sample_expiry_retains_ready_files_and_active_writes_but_releases_abandoned_pending_files(
        file_consumer_store, monkeypatch):
    store = file_consumer_store
    ready, pending = sample(), sample()
    store.audio_vibes.save_sample(ready, 10)

    def interrupted(*args):
        raise OSError('status interruption')

    with monkeypatch.context() as patch:
        patch.setattr(store.audio_vibes.repository, 'complete_sample', interrupted)
        with pytest.raises(OSError, match='status interruption'):
            store.audio_vibes.save_sample(pending, 20)
    paths = {row['id']: Path(row['filename']) for row in store.conn.execute('SELECT * FROM sample_attributes')}
    root = sample_files.directory(store.conn)
    now = time.time() + 31 * 86400

    def collect():
        work = store.retention.managed
        work.close()
        work.contracts = [(root, 'samples')]
        removed = 0
        try:
            while True:
                removed += work.maintain(now)
                if store.retention.database._managed_file_orphans.paths is None:
                    return removed
        finally:
            work.close()

    with store.audio_vibes.sample_files.retained():
        assert collect() == 0
    assert paths[pending['id']].exists()
    assert collect() == 1
    assert paths[ready['id']].exists() and not paths[pending['id']].exists()
    assert store.conn.execute('SELECT file_status FROM sample_attributes WHERE id=?',
                              (pending['id'],)).fetchone()[0] == 'pending'
    store.audio_vibes.save_sample(pending, 30)
    assert store.audio_vibes.samples(pending['run_id']) == [pending]


def test_noncanonical_installed_sample_bytes_remain_readable(file_consumer_store):
    store = file_consumer_store
    value = sample()
    store.audio_vibes.save_sample(value, 10)
    encoded = json.dumps(value, indent=2).encode() + b'\n'
    filename = Path(sample_files._publish(sample_files.directory(store.conn), encoded))
    with store.conn.atomic():
        with coordinate_updates(store.conn, ['sample_attributes']):
            store.conn.execute('UPDATE sample_attributes SET filename=?,content_digest=? WHERE id=?',
                               (str(filename), hashlib.sha256(encoded).hexdigest(), value['id']))
    assert store.audio_vibes.samples(value['run_id']) == [value]
    assert fao.read(filename).bytes == encoded
    with pytest.raises(ValueError, match='byte budget'):
        sample_files.read(filename, max_bytes=8)
