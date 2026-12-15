"""The heuristic cutover preserves saved predictions and their active scores."""

from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core.migrations import migrate, regular, schema_bootstrap


def test_cutover_preserves_predictions_while_replacing_old_fanout(monkeypatch):
    with sqlite3.connect(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE')
        schema_bootstrap.install_release(conn, 1.)
        conn.commit()
        with monkeypatch.context() as previous:
            previous.setattr(regular, 'CHANGES', regular.CHANGES[:270])
            migrate(conn)

        recording = conn.execute(
            "INSERT INTO recordings(identity_key,title,artist) VALUES ('saved-song','Saved song','Artist')"
        ).lastrowid
        version = conn.execute("INSERT INTO vibe_versions(value) VALUES ('saved-calculation')").lastrowid
        prediction = conn.execute(
            "INSERT INTO predictions(recording_id,vibe,score,support,kind,lineage_complete,policy_version_id) "
            "VALUES (?,'relax',.6,.5,'artist',0,?)", (recording, version)
        ).lastrowid
        conn.execute(
            "INSERT INTO recording_vibes(recording_id,vibe,score,support,source,prediction_id,inputs_version_id) "
            "VALUES (?,'relax',.6,.5,'artist',?,?)", (recording, prediction, version))
        conn.execute("INSERT INTO rec_vibe_pending(group_key) VALUES ('[\"artist\",\"[1]\",null]')")
        conn.commit()

        with monkeypatch.context() as heuristic_upgrade:
            heuristic_upgrade.setattr(regular, 'CHANGES', regular.CHANGES[:271])
            migrate(conn)

        assert tuple(conn.execute('SELECT id,score,support FROM predictions WHERE id=?', (prediction,)).fetchone()) == (
            prediction, .6, .5)
        assert tuple(conn.execute('SELECT prediction_id,score,support FROM recording_vibes WHERE recording_id=?',
                                  (recording,)).fetchone()) == (prediction, .6, .5)
        assert conn.execute("SELECT 1 FROM rec_vibe_pending WHERE group_key='*'").fetchone()
        assert not conn.execute("SELECT 1 FROM rec_vibe_pending WHERE substr(group_key,1,1)='['").fetchone()
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
