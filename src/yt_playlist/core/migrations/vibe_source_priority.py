"""Prefer artist evidence over AcousticBrainz when direct audio is unavailable."""
from .. import destination_schema
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'vibe_source_priority'
VIEW = 'served_vibe_fits'
PREVIOUS_PRIORITY = "WHEN 'acousticbrainz_estimate' THEN 1 ELSE 2 END"
PRIORITY = "WHEN 'acousticbrainz_estimate' THEN 2 ELSE 1 END"


def predecessor(sql):
    return sql.replace(PRIORITY, PREVIOUS_PRIORITY)


def install(conn, _context):
    from .optimize_schema_views import PREDECESSOR_SERVED_VIBE_FITS
    from .vibe_version_removal import predecessor as before_version_removal
    sql = before_version_removal((PREDECESSOR_SERVED_VIBE_FITS,))[0]
    conn.execute(f'DROP VIEW {VIEW}')
    conn.execute(sql)
    # Existing AcousticBrainz scores suppressed artist prediction preparation.
    # Revisit them through the normal resumable content queue.
    active = conn.execute("SELECT cursor FROM rec_vibe_pending WHERE group_key='*'").fetchone()
    conn.execute('INSERT OR IGNORE INTO rec_vibe_pending(group_key) VALUES (?)',
                 ('*next' if active and active[0] else '*',))


def validate(conn):
    if conn.execute("SELECT 1 FROM schema_changes WHERE name='optimize_schema_views'").fetchone():
        return
    sql = definitions(conn, (VIEW,)).get(VIEW, '')
    if PRIORITY not in sql:
        raise MigrationError('Vibe scores do not prefer artist evidence over AcousticBrainz')
