"""Playlist lifecycle, curation and playback writers publish refresh requests."""
from .. import destination_schema
from ..schema_contract import MigrationError
from . import consolidate_schema_triggers

NAME = 'remove_playlist_and_playback_refresh_triggers'
NAMES = tuple('rec_capture_' + table + '_' + event
              for table in ('playlists', 'playlist_scope_preferences', 'player_events')
              for event in ('insert', 'update', 'delete'))


def predecessor(statements):
    """Restore C309 definitions only for installed-schema admission."""
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER rec_capture_')}
    return (*statements, *(definitions[name].partition('BEGIN ')[0] + consolidate_schema_triggers._SINGLE_REFRESH
                          for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete playlist and playback refresh trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit playlist and playback refresh triggers remain')
