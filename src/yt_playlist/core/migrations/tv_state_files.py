"""Move complete TV preparation and artwork documents to managed files."""
import json

from yt_playlist.core import destination_schema
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import TV

NAME = 'tv_state_files'
KEYS = {'tv_prepared_pool': 'pool', 'tv_artwork': 'artwork',
        'tv_visual_checks': 'visuals', 'tv_draw': 'draw'}
COLUMN = "tv_artwork TEXT CHECK(tv_artwork IS NULL OR json_type(tv_artwork) IS 'object')"
TRIGGERS = ('tv_artwork_retains_artist_delete', 'tv_artwork_retains_artist_rekey')


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith('CREATE TABLE artists ('):
            end = sql.rfind(')')
            sql = sql[:end] + ', ' + COLUMN + sql[end:]
        result.append(sql)
    guards = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
              if sql.startswith('CREATE TRIGGER ')}
    return (*result, *(guards[name] for name in TRIGGERS))


def install(conn, _context):
    rows = list(conn.execute('SELECT key,value FROM settings WHERE key IN (?,?,?,?)', tuple(KEYS)))
    try:
        documents = {KEYS[key]: json.loads(raw) for key, raw in rows}
        artists = {str(identity): json.loads(raw) for identity, raw in conn.execute(
            'SELECT id,tv_artwork FROM artists WHERE tv_artwork IS NOT NULL')}
        if artists or 'artwork' in documents:
            state = documents.setdefault('artwork', {'results': {}, 'requests': {}, 'revisions': {}})
            state['artist_values'] = artists
    except (ValueError, TypeError) as error:
        raise MigrationError('Invalid TV document; source data was preserved') from error
    for name, value in documents.items():
        TV.write(conn, name, value)
        if TV.read(conn, name) != value:
            raise MigrationError('TV document conversion was incomplete')
    for name in TRIGGERS:
        conn.execute(f'DROP TRIGGER "{name}"')
    conn.execute('ALTER TABLE artists DROP COLUMN tv_artwork')
    conn.executemany('DELETE FROM settings WHERE key=?', [(key,) for key in (*KEYS, 'tv_prepared_pool_present')])


def validate(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?,?,?,?)',
                    (*KEYS, 'tv_prepared_pool_present')).fetchone():
        raise MigrationError('TV documents remain in settings')
    if any(row[1] == 'tv_artwork' for row in conn.execute('PRAGMA table_info(artists)')):
        raise MigrationError('TV artwork remains in artists')
