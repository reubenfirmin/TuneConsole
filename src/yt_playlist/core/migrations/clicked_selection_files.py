"""Keep captured genre choices beside their generation's prepared files."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import PREPARATION

NAME = 'clicked_selection_files'
COLUMNS = tuple(f"clicked_{field}_genres TEXT CHECK(clicked_{field}_genres IS NULL OR json_type(clicked_{field}_genres) IS 'array')"
                for field in ('include', 'avoid'))


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith(('CREATE TABLE recommendation_generations (', 'CREATE TABLE "recommendation_generations" (')):
            start = sql.index('(') + 1
            sql = sql[:start] + ', '.join(COLUMNS) + ',' + sql[start:]
        result.append(sql)
    return tuple(result)


def install(conn, _context):
    for identity, include, avoid in list(conn.execute('SELECT id,clicked_include_genres,clicked_avoid_genres '
            'FROM recommendation_generations WHERE clicked_lane IS NOT NULL OR clicked_include_genres IS NOT NULL OR clicked_avoid_genres IS NOT NULL')):
        value = {'include_genres': json.loads(include or '[]'), 'avoid_genres': json.loads(avoid or '[]')}
        PREPARATION.write(conn, f'clicked:{identity}', value)
        if PREPARATION.read(conn, f'clicked:{identity}') != value:
            raise MigrationError('Clicked genre conversion was incomplete')
    for column in COLUMNS:
        conn.execute(f'ALTER TABLE recommendation_generations DROP COLUMN {column.split()[0]}')


def validate(conn):
    if {column.split()[0] for column in COLUMNS} & {r[1] for r in conn.execute('PRAGMA table_info(recommendation_generations)')}:
        raise MigrationError('Clicked genres remain in SQLite')
