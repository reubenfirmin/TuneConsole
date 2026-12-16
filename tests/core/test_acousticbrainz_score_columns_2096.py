"""Preserve fixed scores, missing evidence and refresh progress through cutover."""
from contextlib import closing
from dataclasses import replace
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.core.test_repository_publication_guards_2249 import install_publication_predecessor
from yt_playlist.composition.store import Store
from yt_playlist.core.db_revisions import column_group_reads
from yt_playlist.core.migrations import acousticbrainz_score_columns as change, migrate, regular
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import acousticbrainz_projection as scores


def test_populated_upgrade_rolls_back_then_preserves_scores_and_restart(tmp_path, monkeypatch):
    path = tmp_path / 'scores.db'
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
    saved = {'cruise': 0, 'release': 1, 'relax': .12345678901234568, 'uplift': .0828687554581145}
    with closing(store.conn) as conn:
        install_publication_predecessor(store, boundary)
        with conn.atomic():
            recording = conn.execute('INSERT INTO recordings(identity_key,acousticbrainz_estimates) VALUES (?,?)',
                                     ('populated', json.dumps(saved))).lastrowid
            empty = conn.execute("INSERT INTO recordings(identity_key) VALUES ('empty')").lastrowid
            conn.execute("INSERT INTO rec_vibe_pending(group_key,cursor) VALUES ('*acousticbrainz','42')")
        pending = list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position')))
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        trigger_count = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        expected = dict(conn.execute('SELECT e.key,e.value FROM recordings r,json_each(r.acousticbrainz_estimates) e WHERE r.id=?',
                                     (recording,)))
        migration = regular.CHANGES[boundary]
        def interrupted(connection, context):
            migration.apply(connection, context)
            raise RuntimeError('interrupted score conversion')
        with monkeypatch.context() as patch:
            patch.setattr(regular, 'CHANGES', (*regular.CHANGES[:boundary], replace(migration, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted score conversion'):
                migrate(conn)
        assert json.loads(conn.execute('SELECT acousticbrainz_estimates FROM recordings WHERE id=?',
                                       (recording,)).fetchone()[0]) == saved
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == history
        store.init_schema()
        assert scores.values(conn.execute('SELECT * FROM recordings WHERE id=?', (recording,)).fetchone()) == expected
        assert scores.values(conn.execute('SELECT * FROM recordings WHERE id=?', (empty,)).fetchone()) == {}
        assert list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position'))) == pending
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:len(history)] == history
        assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == trigger_count
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    with closing(Store.open_current(path).conn) as conn:
        assert scores.values(conn.execute('SELECT * FROM recordings WHERE id=?', (recording,)).fetchone()) == expected
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE sql LIKE '%acousticbrainz_estimates TEXT%'").fetchone()


def test_invalid_stored_score_keeps_old_storage_for_repair(tmp_path):
    store = Store(tmp_path / 'invalid.db')
    with closing(store.conn) as conn:
        boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
        install_publication_predecessor(store, boundary)
        with conn.atomic():
            conn.execute("INSERT INTO recordings(identity_key) VALUES ('invalid')")
        for invalid in (None, '0.4', [0.4], True, -.01, 1.01):
            with conn.atomic():
                conn.execute('UPDATE recordings SET acousticbrainz_estimates=?', (json.dumps({'relax': invalid}),))
            with pytest.raises(MigrationError, match='Invalid stored AcousticBrainz estimate'):
                migrate(conn)
            assert 'acousticbrainz_estimates' in {row[1] for row in conn.execute('PRAGMA table_info(recordings)')}
            assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == boundary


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
