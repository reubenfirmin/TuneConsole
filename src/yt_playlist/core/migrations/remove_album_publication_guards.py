"""Remove album publication guards after repository cutover."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_album_publication_guards'
NAMES = (
    'album_current_tracklist_insert',
    'album_current_tracklist_update',
    'album_occurrence_frozen_delete',
    'album_occurrence_frozen_insert',
    'album_occurrence_frozen_update',
    'album_occurrence_resolution',
    'album_source_agreement_insert',
    'album_source_agreement_update',
    'album_source_frozen_delete',
    'album_source_frozen_update',
    'album_tracklist_finish',
    'album_tracklist_frozen',
    'album_tracklist_initial',
    'album_tracklist_provider_insert',
    'album_tracklist_provider_update',
)


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    for name, event in zip(('album_source_agreement_insert', 'album_source_agreement_update'), ('INSERT', 'UPDATE')):
        definitions[name] = f"""CREATE TRIGGER {name} BEFORE {event} ON album_occurrence_sources
            WHEN NOT EXISTS(SELECT 1 FROM album_track_occurrences o JOIN track_sources s ON s.id=NEW.entry_id
                WHERE o.id=NEW.occurrence_id AND o.recording_id=s.recording_id
                  AND NEW.provider=s.source_type)
            BEGIN SELECT RAISE(ABORT,'Album occurrence source disagrees with its subject or provider'); END"""
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete album publication guards inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit album publication guards remain')
