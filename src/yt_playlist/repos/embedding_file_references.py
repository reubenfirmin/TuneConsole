"""Installed vector order, publication and file heads; SQL only."""
import sqlite3

from yt_playlist.repos import artist_catalog as artists
from yt_playlist.core.schema_contract import tokens
from yt_playlist.core.schema_inspection import definitions
from yt_playlist.repos.sql import in_placeholders


def available(conn):
    return conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='recording_embedding_files'").fetchone() is not None


def relation(kind):
    """Return the fixed SQL table name for an embedding subject kind."""
    if kind not in ('recording', 'artist'):
        raise ValueError('Invalid embedding kind')
    return f'{kind}_embedding_files'


def selected_documents(conn):
    if available(conn):
        sql = definitions(conn, ('recording_embedding_files',)).get('recording_embedding_files')
        identity = 'file_id' if 'file_id' in tokens(sql) else 'NULL'
        for kind in ('recording', 'artist'):
            for publication, file_id in conn.execute(f'SELECT DISTINCT publication,{identity} FROM {kind}_embedding_files'):
                yield kind, publication, file_id


def publish_prepared(conn, kind, space, version, rows):
    if not conn.in_transaction:
        raise RuntimeError('Embedding file publication requires a writer reservation')
    columns = f'{kind}_id,space,model_version,dimensions,publication,position,insertion_order,built_at,file_id'
    values = [(subject, space, version, dimensions, publication, position, order, built, None)
              for subject, dimensions, publication, position, order, built in rows]
    conn.executemany(f'INSERT INTO {kind}_embedding_files({columns}) VALUES (?,?,?,?,?,?,?,?,?) '
        f'ON CONFLICT({kind}_id,space,model_version) DO UPDATE SET publication=excluded.publication,'
        'position=excluded.position,built_at=excluded.built_at,file_id=excluded.file_id', values)


# These names are the fitter's existing message fields, not SQL identifiers.
SPACES = {
    'rec_vectors': ('recording', 'collaborative'),
    'rec_content_vectors': ('recording', 'content_library'),
    'rec_discovered_content_vectors': ('recording', 'content_discovery'),
    'rec_artist_vectors': ('artist', 'collaborative'),
    'rec_artist_content_vectors': ('artist', 'content'),
}


def descriptor(name):
    try:
        kind, space = SPACES[name]
    except KeyError:
        raise ValueError('Invalid training model table') from None
    table = relation(kind)
    return kind, space, table, f'{kind}_id'


def head(conn, name):
    _kind, space, table, _column = descriptor(name)
    row = conn.execute(f'SELECT model_version,dimensions FROM {table} WHERE space=? LIMIT 1',
                       (space,)).fetchone()
    return tuple(row) if row else None


def row_facts(conn, name, *, keys=None):
    kind, space, table, column = descriptor(name)
    if kind == 'recording':
        subject = 'recordings'
        key = 's.identity_key'
        active = 's.redirect_recording_id IS NULL'
    else:
        subject = 'artists'
        key = "'@artist:'||s.id"
        active = 's.redirect_artist_id IS NULL'
    source = (f'{subject} s CROSS JOIN {table} e ON s.id=e.{column}' if keys is not None else
              f'{table} e JOIN {subject} s ON s.id=e.{column}')
    sql = (f'SELECT {key},e.dimensions,e.publication,e.position,e.file_id FROM {source} '
           f'WHERE e.space=? AND {active}')
    args = [space]
    if keys is not None:
        keys = list(dict.fromkeys(keys))
        if not keys:
            return []
        if kind == 'recording':
            sql += ' AND s.identity_key IN (' + in_placeholders(keys) + ')'
            args.extend(keys)
        else:
            subjects = [int(key[8:]) for key in keys
                        if isinstance(key, str) and key.startswith('@artist:') and key[8:].isdigit()]
            if not subjects:
                return []
            sql += ' AND s.id IN (' + in_placeholders(subjects) + ')'
            args.extend(subjects)
    # Source insertion order is part of the discovered cohort's tied rankings.
    sql += ' ORDER BY e.insertion_order' if space == 'content_discovery' else f' ORDER BY {key}'
    return [(key, None, dimensions, (publication, file_id) if file_id is not None else publication, position)
            for key, dimensions, publication, position, file_id in conn.execute(sql, args)]


def count(conn, name):
    _kind, space, table, _column = descriptor(name)
    return conn.execute(f'SELECT COUNT(*) FROM {table} WHERE space=?', (space,)).fetchone()[0]


def owner(conn, kind, key):
    if kind == 'recording':
        row = conn.execute('SELECT r.id FROM recordings r WHERE r.identity_key=? '
                           'AND r.redirect_recording_id IS NULL',
                           (key,)).fetchone()
        subject = row[0] if row else None
    else:
        subject = artists.lookup(conn, key)
        if isinstance(key, int) or str(key).startswith('@artist:'):
            try:
                supplied = int(str(key).removeprefix('@artist:'))
            except ValueError:
                supplied = None
            if supplied != subject:
                subject = None
    if subject is None:
        raise sqlite3.IntegrityError(f'Unknown current {kind} owner: {key!r}')
    return subject


def retracted_subjects(conn, kind, removed):
    retracted = []
    for key in removed:
        # A retired owner can be retracted without resolving it to a survivor.
        if kind == 'recording':
            row = conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key,)).fetchone()
            subject = row[0] if row else None
        else:
            subject = int(key[8:]) if str(key).startswith('@artist:') else artists.lookup(conn, key)
        retracted.append(subject)
    return retracted


def current_orders(conn, name, subjects, retracted):
    _kind, space, table, column = descriptor(name)
    qs = in_placeholders(subjects)
    orders = dict(conn.execute(f'SELECT {column},insertion_order FROM {table} '
        f'WHERE space=? AND {column} IN ({qs})', (space, *subjects)))
    removed_subjects = [subject for subject in retracted if subject is not None]
    excluded = (f' AND {column} NOT IN (' + in_placeholders(removed_subjects) + ')'
                if removed_subjects else '')
    order = conn.execute(f'SELECT COALESCE(MAX(insertion_order),0) FROM {table} '
        'WHERE space=?' + excluded, (space, *removed_subjects)).fetchone()[0]
    return orders, order


def install_publication(conn, publication):
    """Only SQL references change after the snapshot has been revalidated."""
    if not conn.in_transaction:
        raise RuntimeError('Embedding publication requires an outer transaction')
    kind, space, table, column = descriptor(publication.name)
    removed = [(subject, space) for subject in publication.removed if subject is not None]
    if publication.replace:
        conn.execute(f'DELETE FROM {table} WHERE space=?', (space,))
    if removed:
        conn.executemany(f'DELETE FROM {table} WHERE {column}=? AND space=?', removed)
    if publication.files is not None:
        publish_prepared(conn, kind, space, publication.model_version, publication.files)
