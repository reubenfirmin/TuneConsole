"""Filesystem references for retained listening evidence."""
from yt_playlist.core import evidence_ledger
from yt_playlist.core.evidence_paths import record_id
from yt_playlist.repos.schema_inspection import definitions
from yt_playlist.repos import evidence_file_writes


def directory(conn):
    return evidence_ledger.directory(conn)


def references(conn):
    root = directory(conn)
    owned = _native_owners(conn)
    for kind in sorted(evidence_ledger.EvidenceLedger.KINDS):
        yield from (path for path in sorted((root / kind).glob('*/*.json'))
                    if record_id(path) is None or record_id(path) in owned)


def _native_owners(conn):
    if not definitions(conn, ('collection_file_writes',)):
        return {}
    return {identity: (kind, key, digest, size) for (kind, key), (identity, digest, size)
            in evidence_file_writes.references(conn).items()}
