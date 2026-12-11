"""Profile heads and supported installed file references; SQL only."""
from yt_playlist.core.schema_contract import tokens
from yt_playlist.repos.schema_inspection import definitions as schema_objects
from yt_playlist.core.sql import in_placeholders

KINDS = ('recording', 'source')


def identity(conn, kind, key):
    if kind == 'source':
        return key
    row = conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key,)).fetchone()
    if row is None:
        raise ValueError('Unknown recording profile owner')
    return row[0]


def reference_rows(conn, kind, keys):
    """Read the selected file heads before accessing the files."""
    keys = list(dict.fromkeys(keys))
    if len(keys) > 512:
        raise ValueError('Musical profile page exceeds 512 identities')
    if not keys:
        return []
    marks = in_placeholders(keys)
    table, key, identity = {'recording': ('recordings', 'identity_key', 'id'),
                            'source': ('rec_musical_sources', 'source_key', 'source_key')}[kind]
    rows = conn.execute(f"SELECT {key},'',musical_profile_version,musical_profile_digest,{identity},"
        f'musical_profile_publication,musical_profile_size,musical_profile_file_id FROM {table} '
        f'WHERE {key} IN ({marks}) AND musical_profile_version IS NOT NULL '
        'ORDER BY musical_profile_publication', keys)
    return [tuple(row[:5]) + ((row[5], row[7]) if row[7] is not None else row[5], row[6]) for row in rows]


def available(conn):
    return conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name IN "
                        "('ix_recordings_musical_profile_version','recording_profile_files') LIMIT 1").fetchone() is not None


def selected_documents(conn):
    # Snapshot export also reads installed databases before the cutover.
    owners = (('recording', 'recordings', 'recording_profile_files'),
              ('source', 'rec_musical_sources', 'source_profile_files'))
    names = [name for _, table, old_table in owners
             for name in (f'ix_{table}_musical_profile_version', old_table)]
    objects = schema_objects(conn, names)
    for kind, table, old_table in owners:
        if f'ix_{table}_musical_profile_version' in objects:
            sql = ('SELECT DISTINCT musical_profile_publication,musical_profile_file_id FROM ' + table +
                   ' WHERE musical_profile_version IS NOT NULL')
        elif old_table in objects:
            column = 'file_id' if 'file_id' in tokens(objects[old_table]) else 'NULL'
            sql = f'SELECT DISTINCT publication,{column} FROM {old_table}'
        else:
            continue
        for digest, file_id in conn.execute(sql):
            yield kind, digest, file_id
