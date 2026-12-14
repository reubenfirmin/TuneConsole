"""SQLite queries for the runtime metadata cutover."""
from yt_playlist.core.metadata_contract import ACTIVE
from yt_playlist.repos.worker_settings import read


PREDECESSOR_ACTIVE_SQL = '(SELECT active FROM metadata_runtime_state WHERE id=1)'
ACTIVE_SQL = f"(SELECT CAST(value AS INTEGER) FROM settings WHERE key='{ACTIVE}')"


def runtime_active(conn):
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='metadata_deliveries'").fetchone() is None:
        return True
    return read(conn, ACTIVE) == '1'


def retire_conflicts(conn, *, entry=None, recording=None):
    """Remove runtime conflict heads before retiring their catalog owner."""
    if entry is not None:
        conn.execute('DELETE FROM metadata_conflicts WHERE entry_id=? AND runtime_id IS NOT NULL', (entry,))
    if recording is not None:
        conn.execute('DELETE FROM metadata_conflicts WHERE recording_id=? AND runtime_id IS NOT NULL', (recording,))
