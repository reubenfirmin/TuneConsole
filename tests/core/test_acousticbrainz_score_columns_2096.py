"""Check score updates and invalidation of cached Vibe reads."""
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.core.db_revisions import column_group_reads
from yt_playlist.repos import acousticbrainz_projection as scores


def test_scalar_updates_clear_and_existing_only_rescore(store):
    conn = store.conn
    with conn.atomic():
        recording = conn.execute("INSERT INTO recordings(identity_key) VALUES ('scores')").lastrowid
        assert not scores.put(conn, recording, 'relax', .8, existing=True)
        scores.put(conn, recording, 'relax', 0.)
        scores.put(conn, recording, 'energize', 1.)
        assert scores.put(conn, recording, 'relax', .8, existing=True)
        scores.remove(conn, [(recording, 'relax')])
        assert not scores.put(conn, recording, 'relax', .9, existing=True)
    assert scores.values(conn.execute('SELECT * FROM recordings WHERE id=?', (recording,)).fetchone()) == {'energize': 1.}
    for column in scores.COLUMNS:
        with pytest.raises(sqlite3.IntegrityError), conn.atomic():
            conn.execute(f'UPDATE recordings SET {column}=? WHERE id=?', ('bad', recording))
    with conn.atomic():
        scores.clear(conn, [recording, recording])
    assert scores.values(conn.execute('SELECT * FROM recordings WHERE id=?', (recording,)).fetchone()) == {}


def test_each_score_invalidates_vibe_reads_without_invalidating_catalog_reads(store):
    entry = store.tracks.upsert_track('revision-song', 'Song', 'Artist')
    recording = store.tracks.catalog_subject(entry)['recording_id']
    for vibe, column in zip(scores.VIBES, scores.COLUMNS):
        with store.read_snapshot() as snapshot:
            with column_group_reads(snapshot.store, 'recordings', 'catalog'):
                snapshot.store.conn.execute('SELECT title FROM recordings WHERE id=?', (recording,)).fetchone()
            with store.conn.atomic():
                scores.put(store.conn, recording, vibe, .2)
            assert snapshot.is_current()
        with store.read_snapshot() as snapshot:
            with column_group_reads(snapshot.store, 'recordings', 'vibe_evidence'):
                snapshot.store.conn.execute(f'SELECT {column} FROM recordings WHERE id=?', (recording,)).fetchone()
            with store.conn.atomic():
                scores.put(store.conn, recording, vibe, .8)
            assert not snapshot.is_current()
