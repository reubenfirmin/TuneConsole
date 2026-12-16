"""Move whole sync progress and fitted AcousticBrainz state to managed files."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import SYNC, FIT

NAME = 'background_document_files'
SYNC_COLUMN = "sync_progress TEXT CHECK(sync_progress IS NULL OR json_type(sync_progress) IS 'object')"
FIT_COLUMN = "acousticbrainz_fit TEXT\n        CHECK(acousticbrainz_fit IS NULL OR (position=0 AND json_type(acousticbrainz_fit) IS 'object'))"


def predecessor(statements):
    result = []
    for sql in statements:
        column = None
        for table in ('accounts', 'playlist_scopes'):
            if sql.startswith((f'CREATE TABLE {table} (', f'CREATE TABLE "{table}" (')):
                column = SYNC_COLUMN
        if sql.startswith(('CREATE TABLE rec_vibe_pending (', 'CREATE TABLE "rec_vibe_pending" (')):
            column = FIT_COLUMN
        if column:
            start = sql.index('(') + 1
            sql = sql[:start] + column + ',' + sql[start:]
        result.append(sql)
    return tuple(result)


def _publish(conn, owner, name, raw):
    value = json.loads(raw)
    owner.write(conn, name, value)
    if owner.read(conn, name) != value:
        raise MigrationError('Background document conversion was incomplete')


def install(conn, _context):
    for key in SYNC.names:
        row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        if row is not None:
            _publish(conn, SYNC, key, row[0])
            conn.execute('DELETE FROM settings WHERE key=?', (key,))
    for table, prefix in (('accounts', 'account:'), ('playlist_scopes', 'scope:')):
        for identity, raw in conn.execute(f'SELECT id,sync_progress FROM {table} WHERE sync_progress IS NOT NULL').fetchall():
            _publish(conn, SYNC, prefix + str(identity), raw)
        conn.execute(f'ALTER TABLE {table} DROP COLUMN sync_progress')
    row = conn.execute('SELECT acousticbrainz_fit FROM rec_vibe_pending WHERE position=0').fetchone()
    if row is not None and row[0] is not None:
        _publish(conn, FIT, 'current', row[0])
    conn.execute('ALTER TABLE rec_vibe_pending DROP COLUMN acousticbrainz_fit')


def validate(conn):
    for table, column in (('accounts', 'sync_progress'), ('playlist_scopes', 'sync_progress'),
                          ('rec_vibe_pending', 'acousticbrainz_fit')):
        if column in {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}:
            raise MigrationError('Background document remains in SQLite')
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?)', SYNC.names).fetchone():
        raise MigrationError('Sync documents remain in settings')
