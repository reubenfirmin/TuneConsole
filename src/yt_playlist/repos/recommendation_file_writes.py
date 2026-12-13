"""SQL identities for the finite recommendation output families.

The calling repository owns its transaction. These functions never access files
or open a transaction.
"""
from yt_playlist.core.document_paths import record_id
from yt_playlist.core.recommendation_content import FILE_IDENTITY, FILE_KIND
from yt_playlist.core.sql import chunked, in_placeholders
from yt_playlist.repos.collection_file_writes import validate_receipt

OWNERS = frozenset({'listening_output_files', 'home_display_files',
                   'recommendation_report_files', 'radio_seed_output'})


def reserve(conn, owner, surface, chunk_key, integrity):
    if owner not in OWNERS:
        raise ValueError('Unknown recommendation file owner')
    return reserve_output(conn, owner, surface, chunk_key, integrity)


def reserve_output(conn, owner, surface, chunk_key, integrity):
    validate_receipt(
        FILE_KIND,
        surface,
        integrity[1],
        subkind=owner,
        revision=chunk_key,
        subject_id=1,
    )
    return conn.execute(
        'INSERT INTO collection_file_writes('
        'kind,subject_id,receipt_subkind,owner_id,owner_revision,content_digest,byte_size,file_status'
        f") VALUES ('{FILE_KIND}',COALESCE((SELECT seq FROM sqlite_sequence "
        "WHERE name='collection_file_writes'),0)+1,?,?,?,?,?,'pending') "
        f'RETURNING {FILE_IDENTITY}',
        (owner, surface, chunk_key, *integrity),
    ).fetchone()[0]


def complete(conn, identity, owner, surface, chunk_key, reference):
    if record_id(reference[0]) != identity:
        raise ValueError('Recommendation file reservation changed before completion')
    changed = conn.execute(
        "UPDATE collection_file_writes SET file_status='ready' "
        f"WHERE kind='{FILE_KIND}' AND {FILE_IDENTITY}=? "
        'AND receipt_subkind=? AND owner_id=? AND owner_revision=? '
        'AND content_digest=? AND byte_size=? '
        "AND file_status='pending'",
        (identity, owner, surface, chunk_key, *reference[1:]),
    ).rowcount
    if changed != 1:
        raise ValueError('Recommendation file reservation changed before completion')


def discard_pending(conn, identities):
    """Delete uncompleted pending recommendation-output reservations."""
    ids = [int(identity) for identity in dict.fromkeys(identities) if type(identity) is int and identity > 0]
    if not ids:
        return 0
    removed = 0
    for batch in chunked(ids):
        marks = in_placeholders(batch)
        removed += conn.execute(
            f"DELETE FROM collection_file_writes WHERE kind='{FILE_KIND}' "
            f'AND {FILE_IDENTITY} IN ({marks}) '
            "AND file_status='pending' AND selected=0 AND display_key IS NULL",
            batch).rowcount
    return removed
