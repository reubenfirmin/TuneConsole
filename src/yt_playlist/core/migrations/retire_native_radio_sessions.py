"""Retire saved Radio sessions that predate app-owned playlists (#2306).

A native session is owned by a provider account. Current Radio sessions are
accountless and own an app playlist. On Air sessions are regenerated from
listening, so old native sessions are removed rather than imported.
"""
from ..schema_contract import MigrationError

NAME = 'retire_native_radio_sessions'


def install(conn, _context):
    conn.execute('DELETE FROM radio_sessions WHERE account_id IS NOT NULL')


def validate(conn):
    if conn.execute('SELECT 1 FROM radio_sessions WHERE account_id IS NOT NULL').fetchone():
        raise MigrationError('Native Radio sessions remain installed')
