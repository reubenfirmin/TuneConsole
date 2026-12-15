"""SQL identities for the finite recommendation output families.

The calling repository owns its transaction. These functions never access files
or open a transaction.
"""
from yt_playlist.core.file_paths import document_record_id as record_id
from yt_playlist.core.recommendation_content import FILE_IDENTITY, FILE_KIND
from yt_playlist.repos import collection_file_writes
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
    collection_file_writes.complete_ready(
        conn, FILE_KIND,
        f'{FILE_IDENTITY}=? AND receipt_subkind=? AND owner_id=? AND owner_revision=? AND content_digest=? AND byte_size=?',
        (identity, owner, surface, chunk_key, *reference[1:]),
        error_message='Recommendation file reservation changed before completion',
    )


def discard_pending(conn, identities):
    """Delete uncompleted pending recommendation-output reservations."""
    return collection_file_writes.delete_identities(
        conn, FILE_KIND, identities, id_column=FILE_IDENTITY,
        extra_where="file_status='pending' AND selected=0 AND display_key IS NULL",
    )
