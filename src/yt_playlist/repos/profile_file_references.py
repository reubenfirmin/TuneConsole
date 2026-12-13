"""Profile heads and selected file references; SQL only."""
from yt_playlist.core.native_metadata_policy import source_key as native_source_key
from yt_playlist.core.sql import in_placeholders

KINDS = ('recording', 'source')


def identity(conn, kind, key):
    if kind == 'source':
        row = conn.execute(
            'SELECT provider,scope,entity_id FROM rec_musical_sources WHERE id=?',
            (key,),
        ).fetchone()
        if row is None:
            raise ValueError('Unknown musical source profile owner')
        return native_source_key(*row)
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
    if kind == 'source':
        rows = conn.execute(
            'SELECT id,provider,scope,entity_id,musical_profile_version,musical_profile_digest,'
            'musical_profile_publication,musical_profile_size,musical_profile_file_id '
            f'FROM rec_musical_sources WHERE id IN ({marks}) AND musical_profile_version IS NOT NULL '
            'ORDER BY musical_profile_publication',
            keys,
        )
        return [
            (row[0], '', row[4], row[5], native_source_key(row[1], row[2], row[3]), (row[6], row[8]), row[7])
            for row in rows
        ]
    rows = conn.execute(
        "SELECT identity_key,'',musical_profile_version,musical_profile_digest,id,"
        'musical_profile_publication,musical_profile_size,musical_profile_file_id FROM recordings '
        f'WHERE identity_key IN ({marks}) AND musical_profile_version IS NOT NULL '
        'ORDER BY musical_profile_publication',
        keys,
    )
    return [tuple(row[:5]) + ((row[5], row[7]), row[6]) for row in rows]


def available(conn):
    return conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='ix_recordings_musical_profile_version'"
                        ).fetchone() is not None


def selected_documents(conn):
    for kind, table in (('recording', 'recordings'), ('source', 'rec_musical_sources')):
        for digest, file_id in conn.execute(
                f'SELECT DISTINCT musical_profile_publication,musical_profile_file_id FROM {table} '
                'WHERE musical_profile_version IS NOT NULL'):
            yield kind, digest, file_id
