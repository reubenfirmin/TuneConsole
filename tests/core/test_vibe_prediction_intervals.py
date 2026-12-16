"""Upgrade retained Vibe predictions to publish their score intervals."""

from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core.migrations import migrate, regular, schema_bootstrap


def test_existing_prediction_is_queued_for_interval_recalculation(monkeypatch):
    with sqlite3.connect(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        schema_bootstrap.install_release(conn, 1.)
        conn.commit()
        with monkeypatch.context() as previous:
            previous.setattr(regular, 'CHANGES', regular.CHANGES[:266])
            migrate(conn)
        recording_id = conn.execute(
            "INSERT INTO recordings(identity_key,title,artist) VALUES ('interval-song','Interval song','Artist')"
        ).lastrowid
        version_id = conn.execute("INSERT INTO vibe_versions(value) VALUES ('saved-model')").lastrowid
        prediction_id = conn.execute(
            "INSERT INTO predictions(recording_id,vibe,score,support,kind,lineage_complete,policy_version_id) "
            "VALUES (?,'relax',0.6,0.5,'artist',0,?)", (recording_id, version_id)).lastrowid
        conn.execute(
            "INSERT INTO recording_vibes(recording_id,vibe,score,support,source,prediction_id,inputs_version_id) "
            "VALUES (?,'relax',0.6,0.5,'artist',?,?)", (recording_id, prediction_id, version_id))
        conn.execute("INSERT OR IGNORE INTO rec_vibe_pending(group_key) VALUES ('*')")
        conn.execute("UPDATE rec_vibe_pending SET cursor='interval-song' WHERE group_key='*'")
        conn.commit()
        with monkeypatch.context() as interval_upgrade:
            interval_upgrade.setattr(regular, 'CHANGES', regular.CHANGES[:267])
            migrate(conn)
        assert conn.execute("SELECT cursor FROM rec_vibe_pending WHERE group_key='*'").fetchone()[0] == 'interval-song'
        assert conn.execute("SELECT 1 FROM rec_vibe_pending WHERE group_key='*next'").fetchone()
        assert conn.execute('SELECT interval90 FROM predictions WHERE id=?', (prediction_id,)).fetchone()[0] is None
        assert conn.execute('PRAGMA foreign_key_check').fetchone() is None
