"""Publish a collection document inside the owner's existing write transaction."""
from yt_playlist.core.collection_recovery import RecoveryFiles, directory
from yt_playlist.repos import collection_file_writes


def publish(conn, kind, owner, value, *, age=None):
    files = RecoveryFiles(directory(conn))
    integrity = files.describe(kind, owner, value)
    identity = collection_file_writes.reserve(conn, kind, owner, integrity)
    reference = files.publish_reserved(identity, kind, owner, value, expected=integrity, age=age)
    collection_file_writes.complete(conn, identity, kind, owner, reference)
    return reference
