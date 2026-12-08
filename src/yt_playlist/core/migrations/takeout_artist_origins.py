"""Attribute imported artists to the existing Takeout import record."""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'takeout_artist_origins'
OLD_KINDS = "'discovery','spotify_export','spotify_model','legacy_unknown'"
KINDS = "'discovery','spotify_export','spotify_model','legacy_unknown','takeout_export'"
COLUMN = ("takeout_import_id INTEGER REFERENCES takeout_imports(id) "
          "CHECK((takeout_import_id IS NOT NULL)=(kind='takeout_export'))")
INDEX = 'ix_discovery_origin_takeout_import'


def install(conn, _context):
    sql = definitions(conn, ('discovery_origins',))['discovery_origins']
    if sql.count(OLD_KINDS) != 1:
        raise MigrationError('Unexpected Discovery origin kinds')
    # Extend the existing constraint in place, preserving IDs and all source
    # links. Historical generic origins cannot be attributed from these rows.
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute("UPDATE main.sqlite_schema SET sql=? WHERE type='table' AND name='discovery_origins'",
                     (sql.replace(OLD_KINDS, KINDS, 1),))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')
    conn.execute(f'ALTER TABLE discovery_origins ADD COLUMN {COLUMN}')
    conn.execute(f'CREATE UNIQUE INDEX {INDEX} ON discovery_origins(takeout_import_id) '
                 "WHERE kind='takeout_export'")


def validate(conn):
    installed = definitions(conn, ('discovery_origins', INDEX))
    if (KINDS not in installed.get('discovery_origins', '')
            or COLUMN not in installed['discovery_origins'] or INDEX not in installed):
        raise MigrationError('Takeout artist attribution is missing')
