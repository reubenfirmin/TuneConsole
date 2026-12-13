"""Filesystem references for retained listening evidence."""
from yt_playlist.core import evidence_ledger
from yt_playlist.core.evidence_paths import record_path
from yt_playlist.repos import evidence_file_writes


def directory(conn):
    return evidence_ledger.directory(conn)


def references(conn):
    root = directory(conn)
    for (kind, key), (identity, digest, size) in evidence_file_writes.references(conn).items():
        yield record_path(root, kind, identity)
