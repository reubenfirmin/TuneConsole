"""Managed files for collection records and installed recovery state."""
import hashlib
from pathlib import Path
import tempfile
from functools import wraps

from .packed_documents import publish_encoded as _publish_encoded
from .file_collection import retained_reader
from .collection_files import FORMAT, KINDS, MAX_BYTES, RecoveryFiles, encode, read, record_id
from yt_playlist.repos.connection import database_filename


def root_for_database(database, memory_key):
    if database:
        path = Path(database).resolve()
        return path.with_name(path.name + '.collections')
    return Path(tempfile.gettempdir()) / 'tuneconsole-collections' / memory_key


def directory(conn):
    database = database_filename(conn)
    return root_for_database(database, getattr(conn, '_policy_memory_key', str(id(conn))))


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
