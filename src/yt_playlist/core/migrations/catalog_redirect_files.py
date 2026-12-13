"""Keep redirect identities relational and their retained identity proofs in files."""
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import REDIRECTS
from .drop_dead_schema_columns import _rewrite_table_sql

NAME = 'catalog_redirect_files'
ARTIST_OLD = "CHECK((redirect_artist_id IS NULL AND redirect_source IS NULL AND redirect_created_at IS NULL) OR (redirect_artist_id IS NOT NULL AND redirect_source IS NOT NULL AND redirect_created_at IS NOT NULL))"
ARTIST_NEW = ARTIST_OLD.replace(' AND redirect_source IS NULL', '').replace(' AND redirect_source IS NOT NULL', '')
RECORDING_OLD = "CHECK((redirect_recording_id IS NULL AND redirect_source IS NULL AND redirect_evidence IS NULL) OR (redirect_recording_id IS NOT NULL AND redirect_source IS NOT NULL AND redirect_evidence IS NOT NULL))"
GUARDS = ('artist_redirect_insert', 'artist_redirect_update')


def predecessor(statements):
    from .artist_provider_reconciliation import TRIGGERS
    result = []
    for sql in statements:
        if sql.startswith(('CREATE TABLE artists (', 'CREATE TABLE "artists" (')):
            sql = sql.replace(ARTIST_NEW, ARTIST_OLD)
            start = sql.index('(') + 1
            sql = sql[:start] + 'redirect_source TEXT,' + sql[start:]
        elif sql.startswith(('CREATE TABLE recordings (', 'CREATE TABLE "recordings" (')):
            start = sql.index('(') + 1
            sql = sql[:start] + 'redirect_source TEXT,redirect_evidence TEXT ' + RECORDING_OLD + ',' + sql[start:]
        result.append(sql)
    return (*result, *TRIGGERS.values())


def install(conn, _context):
    for identity, source in conn.execute('SELECT id,redirect_source FROM artists WHERE redirect_source IS NOT NULL').fetchall():
        _publish(conn, f'artist:{identity}', {'source': source})
    for identity, source, evidence in conn.execute('SELECT id,redirect_source,redirect_evidence FROM recordings '
                                                  'WHERE redirect_source IS NOT NULL OR redirect_evidence IS NOT NULL').fetchall():
        _publish(conn, f'recording:{identity}', {'source': source, 'evidence': evidence})
    for guard in GUARDS:
        conn.execute(f'DROP TRIGGER {guard}')
    _rewrite_table_sql(conn, 'artists', ((ARTIST_OLD, ARTIST_NEW),))
    _rewrite_table_sql(conn, 'recordings', ((RECORDING_OLD, ''),))
    conn.execute('ALTER TABLE artists DROP COLUMN redirect_source')
    conn.execute('ALTER TABLE recordings DROP COLUMN redirect_source')
    conn.execute('ALTER TABLE recordings DROP COLUMN redirect_evidence')


def _publish(conn, name, value):
    REDIRECTS.write(conn, name, value)
    if REDIRECTS.read(conn, name) != value:
        raise MigrationError('Redirect evidence conversion was incomplete')


def validate(conn):
    for table in ('artists', 'recordings'):
        if {'redirect_source', 'redirect_evidence'} & {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}:
            raise MigrationError('Redirect evidence remains in SQLite')
