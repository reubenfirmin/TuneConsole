"""Remove retired values without changing predictions or active refresh progress."""
from contextlib import closing
from dataclasses import replace

import pytest

from tests.core.test_repository_publication_guards_2249 import install_publication_predecessor
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, retire_vibe_intervals as change


def checkpoint_predictions(conn):
    fits = [dict(row) for row in conn.execute('SELECT * FROM recording_vibes ORDER BY recording_id,vibe')]
    predictions = [dict(row) for row in conn.execute(
        'SELECT id,recording_id,vibe,score,support,subgenre_key,kind,lineage_complete,predicted_at '
        'FROM predictions WHERE id IN (SELECT prediction_id FROM recording_vibes '
        'WHERE prediction_id IS NOT NULL) ORDER BY id')]
    return fits, predictions


def test_populated_retirement_rolls_back_and_preserves_current_evidence(tmp_path, monkeypatch):
    path = tmp_path / 'retirement.db'
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
    with closing(store.conn) as conn:
        install_publication_predecessor(store, boundary)
        with conn.atomic():
            rid = conn.execute("INSERT INTO recordings(identity_key) VALUES ('retained')").lastrowid
            pid = conn.execute("INSERT INTO predictions(recording_id,vibe,score,support,kind,lineage_complete,interval90) "
                               "VALUES (?,'relax',.6,.7,'artist',0,'[0.2,0.9]')", (rid,)).lastrowid
            conn.execute("INSERT INTO recording_vibes(recording_id,vibe,score,support,source,prediction_id,"
                         "artist_key,recordings,variance) VALUES (?,'relax',.6,.7,'artist',?,'[1]',3,.02)", (rid, pid))
            conn.execute("DELETE FROM rec_vibe_pending WHERE position>0")
            conn.executemany('INSERT INTO rec_vibe_pending(group_key,revision,cursor) VALUES (?,?,?)',
                             [('*', 3, 'kept-cursor'), ('*next', 1, ''), ('*originals', 2, 'original'),
                              ('*acousticbrainz', 4, '17'), ('@joint-artist:relax:1', 5, '19'),
                              (f'@recording-artist:{rid}', 6, 'recipient'), ('["artist","[1]",null]', 7, 'old')])
        pending = list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position')))
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        fits, predictions = checkpoint_predictions(conn)
        migration = regular.CHANGES[boundary]

        def interrupted(connection, context):
            migration.apply(connection, context)
            raise RuntimeError('interrupted retirement')

        with monkeypatch.context() as trial:
            trial.setattr(regular, 'CHANGES', (*regular.CHANGES[:boundary], replace(migration, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted retirement'):
                migrate(conn)
        assert conn.execute('SELECT interval90 FROM predictions WHERE id=?', (pid,)).fetchone()[0] == '[0.2,0.9]'
        assert list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position'))) == pending
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == history
        store.init_schema()
        assert checkpoint_predictions(conn) == (fits, predictions)
        assert list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position'))) == pending
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:len(history)] == history
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    with closing(Store.open_current(path).conn) as conn:
        assert checkpoint_predictions(conn) == (fits, predictions)
        assert 'interval90' not in {row[1] for row in conn.execute('PRAGMA table_info(predictions)')}
        assert list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position'))) == pending
