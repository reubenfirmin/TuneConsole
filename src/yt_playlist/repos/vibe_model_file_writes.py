"""Pending and ready shared-model file IDs, independent of model digests."""
from yt_playlist.core.vibe_model_files import FILE_KIND
from yt_playlist.repos import collection_file_writes, vibe_model_queries
from yt_playlist.repos.collection_file_writes import validate_receipt

_IDENTITY = 'CAST(owner_id AS INTEGER)'
_KIND = f"kind='{FILE_KIND}'"


def reserve(conn, generation, size):
    next_owner = conn.execute(
        f"SELECT CAST(max(COALESCE((SELECT seq FROM sqlite_sequence WHERE name='collection_file_writes'),0),"
        f"COALESCE(max({_IDENTITY}),0))+1 AS TEXT) FROM collection_file_writes WHERE {_KIND}"
    ).fetchone()[0]
    validate_receipt(FILE_KIND, next_owner, size)
    identity = conn.execute(
        'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status) '
        "VALUES (?,?,?,?,'pending') "
        f'RETURNING {_IDENTITY}',
        (FILE_KIND, next_owner, bytes.fromhex(generation).hex(), size),
    ).fetchone()[0]
    vibe_model_queries.accuracy_changed(conn)
    return identity


def complete(conn, identity, generation, size):
    collection_file_writes.complete_ready(
        conn, FILE_KIND, f'{_IDENTITY}=? AND content_digest=? AND byte_size=?',
        (identity, bytes.fromhex(generation).hex(), size),
        error_message='Shared-model file reservation changed before completion',
    )
    vibe_model_queries.accuracy_changed(conn)


def selected(conn, generation):
    row = conn.execute(f'SELECT {_IDENTITY} FROM collection_file_writes '
        f"WHERE {_KIND} AND content_digest=? AND file_status='ready' ORDER BY {_IDENTITY} DESC LIMIT 1",
        (bytes.fromhex(generation).hex(),)).fetchone()
    return row[0] if row else None


def digest(conn, identity):
    row = conn.execute(f'SELECT content_digest FROM collection_file_writes WHERE {_KIND} AND {_IDENTITY}=?',
                       (identity,)).fetchone()
    return row[0] if row else None


def delete_identities(conn, identities):
    removed = collection_file_writes.delete_identities(conn, FILE_KIND, identities, id_column=_IDENTITY)
    if removed:
        vibe_model_queries.accuracy_changed(conn)
    return removed
