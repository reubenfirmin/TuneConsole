"""Managed files for collection records and installed recovery state."""
import hashlib
from functools import wraps

from . import file_paths
from .packed_documents import publish_encoded as _publish_encoded
from .file_collection import retained_reader
from .collection_files import FORMAT, KINDS, MAX_BYTES, RecoveryFiles, encode, read, record_id


def root_for_database(database, memory_key):
    return file_paths.root_for_database(database, memory_key, 'collections')


def directory(conn):
    return file_paths.directory(conn, 'collections')


def pinned_read(method):
    """Protect referenced files for a read without opening a SQL transaction."""
    @wraps(method)
    def wrapped(conn, *args, **kwargs):
        with retained_reader(directory(conn)):
            return method(conn, *args, **kwargs)
    return wrapped


def publish(conn, kind, owner, value, *, age=None):
    return publish_at(directory(conn), kind, owner, value, age=age)


def publish_at(root, kind, owner, value, *, age=None):
    """Installed preparation/recovery format; runtime writers use reserved IDs."""
    encoded = encode(kind, owner, value)
    digest = hashlib.sha256(encoded).hexdigest()
    filename = _publish_encoded(root, encoded, digest, age=age)
    return filename, digest, len(encoded)
