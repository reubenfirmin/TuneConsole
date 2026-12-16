"""Retain complete learned choice publications in ordinary managed files."""
import json

from yt_playlist.core import destination_schema
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import CHOICES
from yt_playlist.repos.choice_learning_publications import publication_header
from .drop_dead_schema_columns import _rewrite_table_sql

NAME = 'choice_learning_files'
TRIGGERS = ('choice_learned_descriptor_insert', 'choice_learned_descriptor_update')
SURFACES = ('choice_bandit', 'group_choice_bandit', 'choice_interests')
KEYS = tuple('choice_learned:' + surface for surface in SURFACES)
SEQUENCE = 'choice_learning_id_high_water'
OLD_BUDGET = "CASE WHEN kind='playlist-backup' THEN 67108864 ELSE 16777216 END"
FILE_BUDGET = ("CASE WHEN kind='playlist-backup' THEN 67108864 "
               "WHEN kind='choice-learning' THEN 33558528 "
               "WHEN kind='model-run-artifacts' THEN 268435456 ELSE 16777216 END")
OWNER_INDEX = 'ix_state_document_owner'


def predecessor(statements):
    guards = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
              if sql.startswith('CREATE TRIGGER ')}
    return (*(sql.replace(FILE_BUDGET, OLD_BUDGET) for sql in statements
              if not sql.startswith('CREATE INDEX ' + OWNER_INDEX + ' ')),
            *(guards[name] for name in TRIGGERS))


def install(conn, _context):
    _rewrite_table_sql(conn, 'collection_file_writes', ((OLD_BUDGET, FILE_BUDGET),))
    conn.execute(f'CREATE INDEX {OWNER_INDEX} ON collection_file_writes(kind,owner_id)')
    source = list(conn.execute('SELECT key,value FROM settings WHERE key IN (?,?,?,?)', (*KEYS, SEQUENCE)))
    documents = []
    high_water = 0
    try:
        for key, raw in source:
            if key == SEQUENCE:
                high_water = max(high_water, int(raw))
                continue
            value = json.loads(raw)
            if (not isinstance(value, dict) or set(value) != {'id', 'built_at', 'document'}
                    or type(value['id']) is not int or value['id'] < 1 or not isinstance(value['document'], dict)):
                raise ValueError('Invalid learned publication')
            high_water = max(high_water, value['id'])
            documents.append((key.removeprefix('choice_learned:'), value))
    except (ValueError, TypeError) as error:
        raise MigrationError('Invalid learned publication; source settings were preserved') from error
    for surface, value in documents:
        CHOICES.write(conn, surface, value)
        if CHOICES.read(conn, surface) != value:
            raise MigrationError('Learned publication conversion was incomplete')
        CHOICES.write(conn, 'header:' + surface,
                      publication_header(surface, value['id'], value['built_at'], value['document']))
    if high_water:
        CHOICES.write(conn, 'sequence', high_water)
    for name in TRIGGERS:
        conn.execute(f'DROP TRIGGER "{name}"')
    conn.executemany('DELETE FROM settings WHERE key=?', [(key,) for key, _ in source])


def validate(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?,?,?)', (*KEYS, SEQUENCE)).fetchone():
        raise MigrationError('Learned publications remain in settings')
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name IN (?,?)", TRIGGERS).fetchone():
        raise MigrationError('Learned descriptor triggers remain')
