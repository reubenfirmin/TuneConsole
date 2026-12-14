"""Retain qualified local playback in the existing exact listening ledger."""

from .. import destination_schema
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions


NAME = 'device_listening_events'
INDEX = 'uq_device_listening_capture'
RECORDING_INDEX = 'ix_device_listening_reference'
VIEWS = ('play_event_calendar', 'listening_evidence', 'eligible_listening_evidence',
         'listening_daily_items', 'listening_daily_snapshots')
_ACCOUNT = 'account_id INTEGER NOT NULL REFERENCES accounts(id)'
_COLUMNS = (
    'local_entry_id INTEGER REFERENCES track_sources(id)',
    'local_capture_id TEXT CHECK(local_capture_id IS NULL OR length(local_capture_id)=36)',
    'local_recording_reference TEXT CHECK(local_recording_reference IS NULL OR length(local_recording_reference)=36)',
    'local_timezone TEXT',
    'audible_s REAL CHECK(audible_s IS NULL OR audible_s>0)',
    'local_completed_at REAL CHECK(local_completed_at IS NULL OR (local_capture_id IS NOT NULL '
    'AND local_completed_at>=played_at))',
)
_OWNER = (
    'account_id INTEGER REFERENCES accounts(id) CHECK('
    '(account_id IS NULL AND local_entry_id IS NOT NULL AND local_capture_id IS NOT NULL '
    'AND local_recording_reference IS NOT NULL AND local_timezone IS NOT NULL AND audible_s IS NOT NULL '
    'AND video_id IS NULL AND playlist_ytm_id IS NULL AND membership_ref_id IS NULL) OR '
    '(account_id IS NOT NULL AND local_entry_id IS NULL AND local_capture_id IS NULL '
    'AND local_recording_reference IS NULL AND local_timezone IS NULL AND audible_s IS NULL))'
)


def install(conn, _context):
    for column in _COLUMNS:
        conn.execute(f'ALTER TABLE play_events ADD COLUMN {column}')
    sql = definitions(conn, ('play_events',))['play_events']
    if _ACCOUNT not in sql:
        raise MigrationError('Unexpected play event account constraint')

    # Other evidence stores reference these IDs. Reparse just this constraint
    # in the same transaction so the ledger and all references stay in place.
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute("UPDATE main.sqlite_schema SET sql=? WHERE type='table' AND name='play_events'",
                     (sql.replace(_ACCOUNT, _OWNER, 1),))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')

    from . import listening_event_fields, optimize_eligible_listening_evidence
    statements = listening_event_fields.predecessor(
        optimize_eligible_listening_evidence.predecessor(tuple(destination_schema.statements())))
    conn.execute(next(sql for sql in statements if sql.startswith(f'CREATE UNIQUE INDEX {INDEX} ')))
    conn.execute(next(sql for sql in statements if sql.startswith(f'CREATE INDEX {RECORDING_INDEX} ')))
    for view in VIEWS:
        conn.execute(f'DROP VIEW {view}')
        conn.execute(next(sql for sql in statements if sql.startswith(f'CREATE VIEW {view} AS')))


def validate(conn):
    installed = definitions(conn, ('play_events', INDEX, RECORDING_INDEX, *VIEWS))
    # A later bounded change permits measured durations on account-owned listens.
    from .browser_listening_duration import OWNER as browser_owner
    from .local_listening_playlist import OWNER as playlist_owner
    if (len(installed) != len(VIEWS) + 3
            or not any(owner in installed['play_events'] for owner in (_OWNER, browser_owner, playlist_owner))):
        raise MigrationError('Device listening events are missing')
