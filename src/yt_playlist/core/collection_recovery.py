"""Managed files for collection records and installed recovery state."""
from functools import wraps

from . import file_paths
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
