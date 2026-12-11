"""Read current Radio selection inputs without loading preparation workers."""


def selection_run_exists(conn, run):
    return conn.execute('SELECT 1 FROM rec_model_selection_runs WHERE id=?', (run,)).fetchone() is not None


def seed_source_id(conn, video):
    row = conn.execute('SELECT id FROM track_sources WHERE video_id=? ORDER BY id LIMIT 1', (video,)).fetchone()
    return row[0] if row is not None else None


