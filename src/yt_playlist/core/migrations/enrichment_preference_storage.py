"""Cut over provider preferences and the installed genre-default baseline."""
import json

from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'enrichment_preference_storage'
OLD_KEYS = ('enrichment_order', 'genres_seeded', 'genre_catalog_revision', 'genre_defaults')
TABLES = ('genre_catalog_state', 'genre_default_baseline')
STATEMENTS = (
    '''CREATE TABLE genre_catalog_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        initialized INTEGER NOT NULL DEFAULT 0 CHECK (initialized IN (0, 1)),
        catalog_revision TEXT,
        has_default_baseline INTEGER NOT NULL DEFAULT 0 CHECK (has_default_baseline IN (0, 1))
    )''',
    '''CREATE TABLE genre_default_baseline (
        catalog_id INTEGER NOT NULL DEFAULT 1 CHECK (catalog_id = 1)
            REFERENCES genre_catalog_state(id),
        genre_name TEXT NOT NULL CHECK (length(trim(genre_name)) > 0),
        PRIMARY KEY (catalog_id, genre_name)
    )''',
)
# Frozen interpretation of the retired document, including its prerequisite rules.
# Future providers use the ordinary runtime defaults rather than changing this upgrade.
_PROVIDERS = (('musicbrainz', None), ('acousticbrainz', 'musicbrainz'), ('wikidata', 'musicbrainz'),
              ('lastfm', None), ('discogs', None), ('deezer', None), ('itunes', None))


def _provider_values(raw):
    try:
        saved = json.loads(raw or '[]')
    except (ValueError, TypeError):
        saved = []
    enabled, order = {}, []
    known = dict(_PROVIDERS)
    for item in saved if isinstance(saved, list) else []:
        name = item.get('name') if isinstance(item, dict) else None
        if isinstance(name, str) and name in known and name not in enabled:
            order.append(name)
            enabled[name] = bool(item.get('enabled', True))
    for name in known:
        if name not in enabled:
            order.append(name)
            enabled[name] = True
    changed = True
    while changed:
        changed = False
        for index, name in enumerate(order):
            prerequisite = known[name]
            if prerequisite is not None and order.index(prerequisite) > index:
                order.pop(index)
                order.insert(order.index(prerequisite) + 1, name)
                changed = True
                break
    return {key: value for position, name in enumerate(order) for key, value in (
        (f'enrichment:{name}:position', str(position)),
        (f'enrichment:{name}:enabled', str(int(enabled[name]))),
    )}


def install(conn, _context):
    saved = dict(conn.execute('SELECT key,value FROM settings WHERE key IN (?,?,?,?)', OLD_KEYS))
    baseline = None
    if 'genre_defaults' in saved:
        try:
            baseline = json.loads(saved['genre_defaults'])
        except (ValueError, TypeError) as error:
            raise MigrationError('Invalid saved genre-default baseline') from error
        if not isinstance(baseline, list) or any(not isinstance(name, str) or not name.strip() for name in baseline):
            raise MigrationError('Invalid saved genre-default baseline')
    for sql in STATEMENTS:
        conn.execute(sql)
    state = (int(bool(saved.get('genres_seeded'))), saved.get('genre_catalog_revision'), int(baseline is not None))
    conn.execute('INSERT INTO genre_catalog_state VALUES (1,?,?,?)', state)
    names = sorted(set(baseline or []))
    conn.executemany('INSERT INTO genre_default_baseline VALUES (1,?)', [(name,) for name in names])
    if [row[0] for row in conn.execute('SELECT genre_name FROM genre_default_baseline ORDER BY genre_name')] != names:
        raise MigrationError('Genre-default baseline conversion was incomplete')
    if 'enrichment_order' in saved:
        values = _provider_values(saved['enrichment_order'])
        conn.executemany('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE '
                         'SET value=excluded.value', values.items())
        restored = dict(conn.execute("SELECT key,value FROM settings WHERE key LIKE 'enrichment:%'"))
        if any(restored.get(key) != value for key, value in values.items()):
            raise MigrationError('Provider preference conversion was incomplete')
    conn.executemany('DELETE FROM settings WHERE key=?', [(key,) for key in OLD_KEYS])


def validate(conn):
    if definitions(conn, TABLES).keys() != set(TABLES):
        raise MigrationError('Genre catalog state storage is missing')
    if conn.execute('SELECT 1 FROM genre_catalog_state WHERE id=1').fetchone() is None:
        raise MigrationError('Genre catalog state is missing')
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?,?,?) LIMIT 1', OLD_KEYS).fetchone():
        raise MigrationError('Retired enrichment or genre settings remain')
