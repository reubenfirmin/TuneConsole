"""Check Vibe accuracy work and invalidation on a private actual-library snapshot."""

import sqlite3
from contextlib import closing
from time import perf_counter, thread_time, time

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store
from yt_playlist.rec import vibe_accuracy


def test_accuracy_finishes_and_ignores_unrelated_writes():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        state = None
        timings = []
        for _ in range(100):
            start, cpu = perf_counter(), thread_time()
            state = vibe_accuracy.prepare(store, state)
            timings.append((perf_counter() - start, thread_time() - cpu))
            if not state.pending:
                break
        assert state is not None and not state.pending
        assert state.revision is not None
        print(f'accuracy slices={len(timings)} max_wall={max(t[0] for t in timings):.3f}s '
              f'max_cpu={max(t[1] for t in timings):.3f}s', flush=True)

        settled_revision = state.revision
        start, cpu = perf_counter(), thread_time()
        assert vibe_accuracy.prepare(store, state) is state
        print(f'unchanged wall={perf_counter() - start:.3f}s cpu={thread_time() - cpu:.3f}s', flush=True)

        with sqlite3.connect(path) as other:
            other.execute("INSERT INTO settings(key,value) VALUES ('review-1771-unrelated','1')")
        assert store.vibe_predictions.repository.accuracy_revision() == settled_revision
        start, cpu = perf_counter(), thread_time()
        assert vibe_accuracy.prepare(store, state) is state
        print(f'unrelated write wall={perf_counter() - start:.3f}s '
              f'cpu={thread_time() - cpu:.3f}s', flush=True)

        recording = store.conn.execute(
            "SELECT r.id FROM recordings r WHERE NOT EXISTS (SELECT 1 FROM measurements m "
            "WHERE m.recording_id=r.id AND m.vibe='relax' AND m.source='audio_measurement') "
            'ORDER BY r.id LIMIT 1').fetchone()[0]
        version = store.conn.execute('SELECT id FROM vibe_versions ORDER BY id LIMIT 1').fetchone()[0]
        with sqlite3.connect(path) as other:
            other.execute('INSERT INTO measurements '
                          '(recording_id,vibe,score,support,source,model_version_id,input_digest,measured_at) '
                          "VALUES (?,'relax',.5,1,'audio_measurement',?,?,?)",
                          (recording, version, 'review-1771-new-audio', time()))
        assert store.vibe_predictions.repository.accuracy_revision() != settled_revision
        start, cpu = perf_counter(), thread_time()
        changed = vibe_accuracy.prepare(store, state)
        assert changed is state
        print(f'new score wall={perf_counter() - start:.3f}s '
              f'cpu={thread_time() - cpu:.3f}s pending={changed.pending}', flush=True)
