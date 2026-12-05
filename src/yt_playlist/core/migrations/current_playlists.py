"""Include app-owned playlists in the ordinary current-playlist projection."""
from ..schema_contract import MigrationError


NAME = 'current_playlists_include_app_owned'
SQL = ('CREATE VIEW active_playlists AS SELECT p.*,s.provider_playlist_id FROM playlists p '
       'LEFT JOIN playlist_scopes s ON s.id=p.playlist_scope_id WHERE p.is_current=1')


def install(conn, _context):
    conn.execute('DROP VIEW active_playlists')
    conn.execute(SQL)


def validate(conn):
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='view' AND name='active_playlists'").fetchone()
    if row is None or row[0] != SQL:
        raise MigrationError('Current-playlist projection is incompatible')
