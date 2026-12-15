"""Independent checks for upgrade identity safety and repaired evidence."""
from contextlib import ExitStack
from pathlib import Path
from yt_playlist.core import sqlite as sqlite3

import pytest
from tests.prepared_fixture_support import roots

from tests.rec.test_vibe_prediction import capture, controlled_measurements, drain, fits, track
from tests.store_fixture_support import native_sql_calls, without_query_timing
from tests.test_audio_vibes import sample
from yt_playlist.repos import sample_files
from yt_playlist.repos import content_work
from yt_playlist.core.db_revisions import column_group_reads
from yt_playlist.core.migrations import migrate, registry
from yt_playlist.core.migrations.runner import validate_version
from yt_playlist.composition.store import Store


def test_identical_retry_restores_measurement_after_missing_file_was_processed(store):
    _tid, original = track(store, 'original')
    _tid, target = track(store, 'target')
    values = capture(store, 'original')
    drain(store)
    before = fits(store, target)
    filename = store.conn.execute('SELECT filename FROM sample_attributes WHERE id=?',
                                  (values[0]['id'],)).fetchone()[0]
    Path(filename).unlink()
    # Another ordinary catalog change causes the worker to observe the missing
    # file. The absent file itself need not be watched by the application.
    with store.conn:
        content_work.enqueue(store.conn, (original,))
    drain(store)
    partial = fits(store, original)['relax']
    assert partial['source'] == 'audio_measurement'
    assert partial['support'] == pytest.approx(2 / 3)
    assert fits(store, target)['relax']['support'] < before['relax']['support']
    store.audio_vibes.save_sample(values[0], 500)
    drain(store)
    assert fits(store, original)['relax']['support'] == 1
    artists = set(store.vibe_predictions.inputs([original])[original]['artist'])
    assert store.vibe_predictions.joint_inputs(['relax'], 32, artists)['relax'][0]['support'] == 1
    assert fits(store, target) == before


@pytest.mark.parametrize('storage', ['memory', 'file'])
@pytest.mark.parametrize('change', ['metadata', 'rename', 'insert', 'delete', 'rollback', 'unscoped'])
def test_identity_read_guard_keeps_membership_and_unscoped_dependencies(request, storage, change):
    store = request.getfixturevalue('store' if storage == 'memory' else 'file_backed_store')
    try:
        with store.conn:
            store.conn.execute("INSERT INTO recordings(identity_key) VALUES ('original')")
        with store.read_snapshot() as snapshot:
            with column_group_reads(snapshot.store, 'recordings', 'identity'):
                assert len(snapshot.store.conn.execute('SELECT id,identity_key FROM recordings').fetchall()) == 1
            if change == 'unscoped':
                snapshot.store.conn.execute('SELECT bpm FROM recordings').fetchall()
            if change == 'insert':
                store.conn.execute("INSERT INTO recordings(identity_key) VALUES ('added')")
            elif change == 'delete':
                store.conn.execute("DELETE FROM recordings WHERE identity_key='original'")
            elif change == 'rename':
                store.conn.execute("UPDATE recordings SET identity_key='renamed'")
            else:
                store.conn.execute('UPDATE recordings SET bpm=130')
            if change == 'rollback':
                store.conn.rollback()
            else:
                store.conn.commit()
            assert snapshot.publish(lambda: None, validate_inputs=True) is (change in ('metadata', 'rollback'))
    finally:
        store.conn.close()
