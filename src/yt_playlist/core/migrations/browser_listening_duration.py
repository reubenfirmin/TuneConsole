"""Measure browser listens in the same exact-event ledger as local playback."""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions
from .device_listening_storage import _OWNER as PREVIOUS_OWNER

NAME = 'browser_listening_duration'
OWNER = PREVIOUS_OWNER.replace(' AND audible_s IS NULL))', '))')
COLUMNS = (
    'browser_listen_id TEXT',
    'browser_audible_s REAL CHECK(browser_audible_s IS NULL OR browser_audible_s>=0)',
)
INDEX = 'ix_browser_listen'


def install(conn, _context):
    sql = definitions(conn, ('play_events',))['play_events']
    if PREVIOUS_OWNER not in sql:
        raise MigrationError('Unexpected browser listening owner constraint')
    # Retain event IDs and their references; only relax the account-owned
    # duration constraint. No ledger data is copied or converted.
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute("UPDATE main.sqlite_schema SET sql=? WHERE type='table' AND name='play_events'",
                     (sql.replace(PREVIOUS_OWNER, OWNER, 1),))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')
    for column in COLUMNS:
        conn.execute(f'ALTER TABLE play_events ADD COLUMN {column}')
    conn.execute(f'CREATE INDEX {INDEX} ON play_events(account_id,browser_listen_id) '
                 'WHERE browser_listen_id IS NOT NULL')


def validate(conn):
    from .local_listening_playlist import OWNER as playlist_owner
    installed = definitions(conn, ('play_events', INDEX))
    if (not any(owner in installed.get('play_events', '') for owner in (OWNER, playlist_owner)) or INDEX not in installed
            or any(column not in installed['play_events'] for column in COLUMNS)):
        raise MigrationError('Browser listening duration storage is missing')
