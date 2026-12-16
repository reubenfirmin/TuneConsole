"""Listening, playlist and album writers publish their own refresh requests."""
from .. import destination_schema
from ..schema_contract import MigrationError
from . import consolidate_schema_triggers, storage_retention_and_trigger_fixes

NAME = 'remove_recommendation_input_triggers'
NAMES = tuple('rec_capture_' + table + '_' + event
              for table in ('play_events', 'listening_observations', 'playlist_items', 'account_albums',
                            'album_item_observations', 'album_occurrence_sources', 'album_track_occurrences')
              for event in ('insert', 'update', 'delete')) + (
                  'rec_capture_album_publication', 'rec_capture_album_unattributed')


def predecessor(statements):
    """Reconstruct C308 solely to admit installed databases before this removal."""
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER rec_capture_')}
    definitions.update(storage_retention_and_trigger_fixes.UPDATED_TRIGGERS)
    removed = tuple(definitions[name].partition('BEGIN ')[0] + consolidate_schema_triggers._SINGLE_REFRESH
                    for name in NAMES)
    return (*statements, *removed)


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete recommendation input trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit recommendation input triggers remain')
