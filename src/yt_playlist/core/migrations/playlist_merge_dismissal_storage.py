"""Preserve dismissed merge groups in relational playlist-owned storage."""
import json
import math

from ..schema_contract import MigrationError
from yt_playlist.repos.playlist_scopes import ensure
from yt_playlist.repos.schema_inspection import definitions

NAME = 'playlist_merge_dismissal_storage'
OLD_KEY = 'playlist_merge_dismissals'
TABLES = ('playlist_merge_dismissals', 'playlist_merge_dismissal_members')
INDEX = 'playlist_merge_dismissal_member_scope'
STATEMENTS = (
    '''CREATE TABLE playlist_merge_dismissals (
        signature TEXT PRIMARY KEY NOT NULL CHECK (length(signature) > 0),
        created_at REAL CHECK (created_at IS NULL OR abs(created_at) <= 1.7976931348623157e308)
    )''',
    '''CREATE TABLE playlist_merge_dismissal_members (
        signature TEXT NOT NULL REFERENCES playlist_merge_dismissals(signature) ON DELETE CASCADE,
        playlist_scope_id TEXT NOT NULL REFERENCES playlist_scopes(id),
        PRIMARY KEY (signature, playlist_scope_id)
    )''',
    'CREATE INDEX playlist_merge_dismissal_member_scope '
    'ON playlist_merge_dismissal_members(playlist_scope_id)',
)


def install(conn, _context):
    row = conn.execute('SELECT value FROM settings WHERE key=?', (OLD_KEY,)).fetchone()
    try:
        saved = json.loads(row[0]) if row else {}
    except (ValueError, TypeError) as error:
        raise MigrationError('Invalid saved merge dismissals') from error
    if not isinstance(saved, dict):
        raise MigrationError('Invalid saved merge dismissals')
    for sql in STATEMENTS:
        conn.execute(sql)
    for signature, group in saved.items():
        if not isinstance(signature, str) or not signature or not isinstance(group, dict):
            raise MigrationError('Invalid saved merge dismissal')
        members, created = group.get('members'), group.get('created_at')
        if (not isinstance(members, list) or any(not isinstance(member, str) or not member for member in members)
                or (created is not None and (type(created) not in (int, float) or not math.isfinite(created)))):
            raise MigrationError('Invalid saved merge dismissal members or timestamp')
        conn.execute('INSERT INTO playlist_merge_dismissals VALUES (?,?)', (signature, created))
        scopes = sorted({ensure(conn, member) for member in members})
        conn.executemany('INSERT INTO playlist_merge_dismissal_members VALUES (?,?)',
                         [(signature, scope) for scope in scopes])
        restored = [row[0] for row in conn.execute('SELECT playlist_scope_id '
                    'FROM playlist_merge_dismissal_members WHERE signature=? ORDER BY playlist_scope_id', (signature,))]
        if restored != scopes:
            raise MigrationError('Merge dismissal conversion was incomplete')
    if conn.execute('SELECT count(*) FROM playlist_merge_dismissals').fetchone()[0] != len(saved):
        raise MigrationError('Merge dismissal conversion was incomplete')
    conn.execute('DELETE FROM settings WHERE key=?', (OLD_KEY,))


def validate(conn):
    names = (*TABLES, INDEX)
    if definitions(conn, names).keys() != set(names):
        raise MigrationError('Merge dismissal storage is missing')
    if conn.execute('SELECT 1 FROM settings WHERE key=?', (OLD_KEY,)).fetchone():
        raise MigrationError('Retired merge dismissal setting remains')
