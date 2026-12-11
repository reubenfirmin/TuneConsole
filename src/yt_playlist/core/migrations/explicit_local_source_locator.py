"""Use the local source columns as the locator for registered files."""

from ..schema_contract import MigrationError


NAME = 'explicit_local_source_locator'
OLD_CONSTRAINT = 'CHECK((video_id IS NOT NULL)<>(source_ref IS NOT NULL))'
CONSTRAINT = ("CHECK((source_type='local' AND video_id IS NULL AND source_ref IS NULL) OR "
              "(source_type IS NOT 'local' AND (video_id IS NOT NULL)<>(source_ref IS NOT NULL)))")


def install(conn, _context):
    sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name='track_sources'").fetchone()
    if sql.count(OLD_CONSTRAINT) != 1:
        raise MigrationError('Unexpected track source locator constraint')
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute("UPDATE sqlite_schema SET sql=? WHERE type='table' AND name='track_sources'",
                     (sql.replace(OLD_CONSTRAINT, CONSTRAINT, 1),))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')
    # Existing explicit local IDs and paths already identify these rows. Keep
    # their row IDs and recording associations while removing the fake locator.
    conn.execute("UPDATE track_sources SET source_ref=NULL WHERE source_type='local'")


def validate(conn):
    row = conn.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name='track_sources'").fetchone()
    if row is None or CONSTRAINT not in row[0]:
        raise MigrationError('Explicit local source locator constraint is missing')
    if conn.execute("SELECT 1 FROM track_sources WHERE source_type='local' AND source_ref IS NOT NULL LIMIT 1").fetchone():
        raise MigrationError('Local sources retain a prefixed reference')
