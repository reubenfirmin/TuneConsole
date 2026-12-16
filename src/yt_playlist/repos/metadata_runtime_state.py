"""SQLite helpers for runtime metadata conflicts."""


def retire_conflicts(conn, *, entry=None, recording=None):
    """Remove runtime conflict heads before retiring their catalog owner."""
    if entry is not None:
        conn.execute('DELETE FROM metadata_conflicts WHERE entry_id=? AND runtime_id IS NOT NULL', (entry,))
    if recording is not None:
        conn.execute('DELETE FROM metadata_conflicts WHERE recording_id=? AND runtime_id IS NOT NULL', (recording,))
