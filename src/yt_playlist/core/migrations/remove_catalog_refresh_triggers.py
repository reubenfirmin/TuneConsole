"""Publish catalog preparation requests from the repositories that change inputs."""
from .. import destination_schema
from ..schema_contract import MigrationError
from . import consolidate_schema_triggers

NAME = 'remove_catalog_refresh_triggers'
NAMES = tuple('rec_capture_' + suffix for suffix in (
    'recordings_insert', 'recordings_update', 'recordings_delete',
    'track_sources_insert', 'track_sources_update', 'track_sources_delete', 'discovery_candidate')) + tuple(
    'rec_content_' + suffix for suffix in ('recordings_insert', 'track_sources_insert',
    'track_sources_update', 'track_sources_delete', 'discovery_candidate')) + ('recording_discovery_candidate',)


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    definitions.update(consolidate_schema_triggers.CONSOLIDATED_TRIGGERS)
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete catalog refresh trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit catalog refresh triggers remain')
