"""SQLite queries for the runtime metadata cutover."""
from yt_playlist.core.metadata_contract import ACTIVE
from yt_playlist.repos.worker_settings import read


PREDECESSOR_ACTIVE_SQL = '(SELECT active FROM metadata_runtime_state WHERE id=1)'
ACTIVE_SQL = f"(SELECT CAST(value AS INTEGER) FROM settings WHERE key='{ACTIVE}')"


def with_genre_keys(sql):
    return sql.replace('LEFT JOIN metadata_runtime_genres g ON g.id=c.genre_id', '').replace('g.genre_key', 'c.genre_key')


def runtime_active(conn):
    return read(conn, ACTIVE) == '1'
