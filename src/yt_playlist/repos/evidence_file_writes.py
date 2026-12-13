"""SQL identities and selected immutable listening evidence records."""
from yt_playlist.core.evidence_paths import record_key
from yt_playlist.repos.collection_file_writes import validate_receipt


_REFERENCES = """SELECT receipt_subkind,owner_id,file_address,content_digest,byte_size
    FROM collection_file_writes WHERE kind='listening-evidence' AND selected=1"""


def references(conn, keys=None):
    if keys is None:
        return {(kind, key): (identity, digest, size) for kind, key, identity, digest, size in conn.execute(_REFERENCES)}
    result = {}
    for kind, key in keys:
        row = conn.execute(_REFERENCES + ' AND receipt_subkind=? AND owner_id=?', record_key(kind, key)).fetchone()
        if row:
            result[(kind, str(key))] = tuple(row[2:])
    return result


def reference_for_file(conn, identity):
    row = conn.execute(_REFERENCES + ' AND file_address=?', (identity,)).fetchone()
    return {(row[0], row[1]): tuple(row[2:])} if row else {}


def reserve(conn, records):
    result = {}
    for (kind, key), (digest, size) in records.items():
        subkind, oid = record_key(kind, key)
        validate_receipt('listening-evidence', oid, size, subkind=subkind)
        identity = conn.execute(
            'INSERT INTO collection_file_writes(kind,receipt_subkind,owner_id,content_digest,byte_size,file_status) '
            "VALUES ('listening-evidence',?,?,?,?,'pending')",
            (subkind, oid, digest, size),
        ).lastrowid
        result[(kind, str(key))] = identity, digest, size
    return result


def complete(conn, records, previous):
    keys = records.keys()
    if references(conn, keys) != {key: previous[key] for key in keys if key in previous}:
        raise ValueError('Listening evidence changed during file publication')
    for (kind, key), (identity, digest, size) in records.items():
        subkind, oid = record_key(kind, key)
        changed = conn.execute(
            "UPDATE collection_file_writes SET file_status='ready' "
            "WHERE kind='listening-evidence' AND file_address=? "
            "AND receipt_subkind=? AND owner_id=? AND content_digest=? AND byte_size=? AND file_status='pending'",
            (identity, subkind, oid, digest, size),
        ).rowcount
        if changed != 1:
            raise ValueError('Listening evidence differs from its reservation')
        conn.execute(
            "UPDATE collection_file_writes SET selected=0 WHERE kind='listening-evidence' "
            'AND receipt_subkind=? AND owner_id=? AND selected=1',
            (subkind, oid),
        )
        conn.execute("UPDATE collection_file_writes SET selected=1 WHERE kind='listening-evidence' AND file_address=?",
                     (identity,))
