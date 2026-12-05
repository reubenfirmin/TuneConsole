"""Retiring fit checkpoints leaves current songs usable during estimate refresh."""
import pytest

from tests.audio_model_support import save_measured_vibe
from yt_playlist.core.migrations import vibe_confidence


@pytest.mark.parametrize('cursor', ['', '[42]'])
def test_confidence_refresh_preserves_in_flight_cursor_and_saved_scores(store, cursor):
    conn = store.conn
    with conn:
        recording = conn.execute("INSERT INTO recordings(identity_key,title,artist) "
                                 "VALUES ('saved-score','Saved song','Artist')").lastrowid
        save_measured_vibe(conn, recording, 'relax', .8, 'saved-calculation')
        conn.execute("UPDATE vibe_definitions SET joint_head=?,joint_outcome=? WHERE vibe='relax'",
                     ('a' * 64, '{"status":"fit"}'))
        conn.execute('DELETE FROM rec_vibe_pending')
        conn.execute("INSERT INTO rec_vibe_pending(group_key,cursor) VALUES ('*',?)", (cursor,))
    before = [tuple(row) for row in conn.execute('SELECT * FROM recording_vibes')]
    with conn:
        vibe_confidence.install(conn, None)
        vibe_confidence.validate(conn)
    assert tuple(conn.execute("SELECT joint_head,joint_outcome FROM vibe_definitions WHERE vibe='relax'")
                 .fetchone()) == (None, None)
    assert conn.execute("SELECT cursor FROM rec_vibe_pending WHERE group_key='*'").fetchone()[0] == cursor
    assert bool(conn.execute("SELECT 1 FROM rec_vibe_pending WHERE group_key='*next'").fetchone()) == bool(cursor)
    assert [tuple(row) for row in conn.execute('SELECT * FROM recording_vibes')] == before
