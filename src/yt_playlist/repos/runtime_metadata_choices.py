"""Current explicit values and immutable file revision identities on sources."""
import sqlite3

from yt_playlist.repos import source_metadata

TABLE = 'source_metadata_choices'
VIEW = 'current_runtime_choices'
DETAILS = ('id', 'provider_id', 'revision', 'kind', 'text_value', 'number_value', 'genre_key')


def head(conn, entry_id, field_code):
    return conn.execute(
        f'SELECT id, revision FROM {TABLE} WHERE entry_id=? AND field=?',
        (entry_id, field_code),
    ).fetchone()


def next_identity(conn):
    try:
        max_id = conn.execute(f'SELECT COALESCE(MAX(id), 0) FROM {TABLE}').fetchone()[0]
    except sqlite3.OperationalError as error:
        if f'no such table: {TABLE}' not in str(error):
            raise
        max_id = 0
    try:
        pending = conn.execute(
            "SELECT COALESCE(MAX(subject_id), 0) FROM collection_file_writes "
            "WHERE kind='runtime-metadata' AND receipt_subkind='choices'"
        ).fetchone()[0]
    except sqlite3.OperationalError as error:
        if 'no such' not in str(error):
            raise
        pending = 0
    return max(max_id, pending) + 1


def save(conn, entry_id, field_code, identity, provider, revision, kind, text, number, genre):
    existing = conn.execute(
        f'SELECT id FROM {TABLE} WHERE entry_id=? AND field=?',
        (entry_id, field_code),
    ).fetchone()
    choice_id = existing[0] if existing is not None else identity
    conn.execute(
        f'''INSERT INTO {TABLE}(
            entry_id,field,id,provider_id,revision,kind,text_value,number_value,genre_key
        ) VALUES (?,?,?,?,?,?,?,?,?)
        ON CONFLICT(entry_id,field) DO UPDATE SET
            provider_id=excluded.provider_id,
            revision=excluded.revision,
            kind=excluded.kind,
            text_value=excluded.text_value,
            number_value=excluded.number_value,
            genre_key=excluded.genre_key''',
        (entry_id, field_code, choice_id, provider, revision, kind, text, number, genre),
    )
    source_metadata.refresh_entries(conn, (entry_id,))


def relation(conn):
    """Open the prior file inventory during an explicit offline export."""
    installed = conn.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (VIEW,)).fetchone()
    return VIEW if installed else 'metadata_runtime_choices'
