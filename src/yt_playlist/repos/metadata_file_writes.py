"""SQL file reservations and exact revision references for runtime metadata."""
from contextlib import nullcontext

from yt_playlist.core.db_revisions import keyed_reads
from yt_playlist.core.metadata_file_contract import owner_key, revision_key
from yt_playlist.repos.sql import chunked, in_placeholders


def reserve(conn, record):
    owner = record['owner']
    identity = owner[0] if type(owner[0]) is int else None
    return conn.execute('INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status) '
        "VALUES ('runtime-metadata',json_array(?,?,?,?),?,?,'pending')",
        (record['kind'], owner_key(record['kind'], owner), revision_key(record['revision']), identity,
         record['digest'], record['size'])).lastrowid


def complete(conn, record, *, kind, owner, revision):
    if (record['kind'], tuple(record['owner']), record['revision']) != (kind, tuple(owner), revision):
        raise ValueError('Runtime metadata file belongs to a different head')
    kind, owner, revision = record['kind'], owner_key(record['kind'], record['owner']), revision_key(record['revision'])
    changed = conn.execute("UPDATE collection_file_writes SET file_status='ready' "
        "WHERE kind='runtime-metadata' AND file_address=? AND owner_id->>0=? "
        "AND metadata_owner_key=? AND owner_id->>2=? AND content_digest=? AND byte_size=? AND file_status='pending'",
        (record['file_id'], kind, owner, revision, record['digest'], record['size'])).rowcount
    if changed != 1:
        raise ValueError('Runtime metadata file reservation changed before completion')
    if kind == 'alternatives':
        conn.execute("UPDATE collection_file_writes SET selected=0 WHERE kind='runtime-metadata' "
                     "AND owner_id->>0='alternatives' AND metadata_owner_key=? AND selected=1 "
                     'AND file_address<>?', (owner, record['file_id']))
    else:
        conn.execute("UPDATE collection_file_writes SET selected=0 WHERE kind='runtime-metadata' "
                     'AND owner_id->>0=? AND metadata_owner_key=? AND owner_id->>2=? AND selected=1', (kind, owner, revision))
    conn.execute("UPDATE collection_file_writes SET selected=1 WHERE kind='runtime-metadata' AND file_address=?",
                 (record['file_id'],))


def delete_unselected(conn, identities):
    ids = [int(identity) for identity in dict.fromkeys(identities) if type(identity) is int and identity > 0]
    if not ids:
        return 0
    removed = 0
    for batch in chunked(ids):
        marks = in_placeholders(batch)
        removed += conn.execute(
            f"DELETE FROM collection_file_writes WHERE kind='runtime-metadata' "
            f'AND file_address IN ({marks}) AND selected=0', batch).rowcount
    return removed


def reference(conn, kind, owner, revision, *, store=None):
    if revision is None:
        return None
    key = owner_key(kind, owner)
    with keyed_reads(store, 'collection_file_writes', [key]) if store is not None else nullcontext():
        row = conn.execute('SELECT file_address,content_digest,byte_size FROM collection_file_writes '
                           "WHERE kind='runtime-metadata' AND owner_id->>0=? AND metadata_owner_key=? "
                           'AND owner_id->>2=? AND selected=1',
                           (kind, key, revision_key(revision))).fetchone()
    return tuple(row) if row else None


def references(conn, kind, items):
    """Batch lookup of selected runtime-metadata file references: {(owner, revision): tuple | None}."""
    lookup = {}
    keys_by_pair = {}
    for owner, revision in items:
        if revision is None:
            lookup[(owner, revision)] = None
            continue
        key = owner_key(kind, owner)
        rev = revision_key(revision)
        keys_by_pair[(key, rev)] = (owner, revision)
        lookup[(owner, revision)] = None
    pairs = list(keys_by_pair)
    for batch in chunked(pairs):
        values = ','.join('(?,?)' for _ in batch)
        params = [item for pair in batch for item in pair]
        params.append(kind)
        for mkey, rev, address, digest, size in conn.execute(
                f'WITH wanted(mkey,rev) AS (VALUES {values}) '
                'SELECT w.mkey,w.rev,c.file_address,c.content_digest,c.byte_size '
                'FROM wanted w CROSS JOIN collection_file_writes c '
                "WHERE c.kind='runtime-metadata' AND c.selected=1 "
                'AND c.metadata_owner_key=w.mkey AND c.owner_id->>0=? AND c.owner_id->>2=w.rev',
                params):
            pair = keys_by_pair.get((mkey, rev))
            if pair is not None:
                lookup[pair] = (address, digest, size)
    return lookup


def retains(conn, identity):
    return conn.execute("SELECT 1 FROM collection_file_writes WHERE kind='runtime-metadata' "
                        'AND file_address=? AND selected=1', (identity,)).fetchone() is not None


def next_conflict_id(conn):
    following = conn.execute('SELECT max(COALESCE((SELECT max(id) FROM metadata_conflicts),0),'
        "COALESCE((SELECT seq FROM sqlite_sequence WHERE name='metadata_conflicts'),0))+1").fetchone()[0]
    pending = conn.execute("SELECT max(owner_id->>3) FROM collection_file_writes WHERE kind='runtime-metadata' "
                           "AND owner_id->>0='conflicts'").fetchone()[0]
    return max(following, (pending or 0) + 1)
