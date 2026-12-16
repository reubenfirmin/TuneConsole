"""Move saved taste controls to files and retire their JSON retention guards."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import TASTE

NAME = 'taste_control_files'
AXIS_GUARDS = ('mood_taste_retains_taste_axes_delete', 'mood_taste_retains_taste_axes_rekey')
RECORDING_GUARDS = ('mood_taste_retains_recordings_delete', 'mood_taste_retains_recordings_rekey')
CLAUSE = " OR EXISTS(SELECT 1 FROM settings s,json_each(s.value,'$.entries') f WHERE s.key='taste_saved_comparison' AND f.value->>'recording_id'=OLD.id)"


def predecessor(statements):
    from yt_playlist.core import destination_schema
    from .retire_legacy_modes_and_mood_events import NEW_MOOD_RETAINS_DELETE, NEW_MOOD_RETAINS_REKEY
    guards = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
              if sql.startswith('CREATE TRIGGER ')}
    recording_guards = dict(zip(RECORDING_GUARDS, (NEW_MOOD_RETAINS_DELETE, NEW_MOOD_RETAINS_REKEY), strict=True))
    return (*(recording_guards[sql.split()[2]] if sql.startswith('CREATE TRIGGER ') and sql.split()[2] in RECORDING_GUARDS
              else sql for sql in statements), *(guards[name] for name in AXIS_GUARDS))


def install(conn, _context):
    for key in TASTE.names:
        row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        if row is not None:
            value = json.loads(row[0])
            TASTE.write(conn, key, value)
            if TASTE.read(conn, key) != value:
                raise MigrationError('Taste control conversion was incomplete')
            conn.execute('DELETE FROM settings WHERE key=?', (key,))
    for name in AXIS_GUARDS:
        conn.execute(f'DROP TRIGGER "{name}"')
    for name in RECORDING_GUARDS:
        sql = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()[0]
        if CLAUSE not in sql:
            raise MigrationError('Unexpected taste recording retention guard')
        conn.execute(f'DROP TRIGGER "{name}"')
        conn.execute(sql.replace(CLAUSE, ''))


def validate(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?)', TASTE.names).fetchone():
        raise MigrationError('Taste controls remain in settings')
    if any(conn.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (name,)).fetchone() for name in AXIS_GUARDS):
        raise MigrationError('Taste file retention triggers remain')
