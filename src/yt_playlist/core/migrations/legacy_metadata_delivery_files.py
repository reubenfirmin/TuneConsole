"""Immutable responses owned directly by metadata deliveries.

Small responses share bounded packs. SQLite owns every retained range; files
contain no mutable index and never establish provider delivery identity.
"""
from contextlib import contextmanager
import hashlib
from itertools import chain
import json
from pathlib import Path
import tempfile

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core import fao, file_pack
from . import packed_documents
from yt_playlist.core.file_collection import retained_reader
from yt_playlist.core.metadata_file_contract import record_path, record_id
from yt_playlist.core.connection import database_filename, reserve_writer

FORMAT = 'metadata-delivery-1'
MAX_BYTES = file_pack.MAX_BYTES
PACK_BYTES = 256 * 1024
PACK_HEADER = b'TuneConsole metadata deliveries 1\n'


def root_for_database(path, memory_key):
    if path is not None:
        database = Path(path).resolve()
        return database.with_name(database.name + '.metadata')
    return Path(tempfile.gettempdir()) / 'tuneconsole-metadata' / memory_key


def directory(conn):
    path = database_filename(conn)
    return root_for_database(path or None,
        getattr(conn, '_policy_memory_key', f'{id(conn)}'))


def encode(value, *, kind='response'):
    encoded = canonical({'format': FORMAT, 'kind': kind, 'value': value})
    if len(encoded) > MAX_BYTES:
        raise ValueError('Metadata delivery exceeds its raw response byte budget')
    return encoded


def _digest(value):
    return isinstance(value, str) and len(value) == 64 and not set(value) - set('0123456789abcdef')


def publish_encoded(root, records, *, age=None):
    """Yield (filename, record digest, byte size, offset), retaining one pack."""
    def validated_records():
        for record in records:
            check_cancellable_work()
            if not isinstance(record, bytes) or not 0 < len(record) <= MAX_BYTES:
                raise ValueError('Invalid encoded metadata delivery')
            yield record

    yield from packed_documents.pack_encoded(root, validated_records(),
        header=PACK_HEADER, pack_bytes=PACK_BYTES, age=age)


def _range(path, digest, byte_size, offset):
    if (not _digest(digest) or type(byte_size) is not int or not 0 < byte_size <= MAX_BYTES
            or type(offset) is not int or offset < 0):
        raise ValueError('Invalid metadata delivery file range')
    if not _digest(path.stem) and record_id(path) is None:
        raise ValueError('Invalid metadata delivery filename')


def _decoded(path, digest, offset, encoded, kind):
    if not offset and record_id(path) is None and path.stem != digest:
        raise ValueError('Metadata delivery file does not match its owned content')
    document = json.loads(encoded)
    if (not isinstance(document, dict) or set(document) != {'format', 'kind', 'value'}
            or document['format'] != FORMAT or document['kind'] != kind
            or canonical(document) != encoded):
        raise ValueError('Unsupported or noncanonical metadata delivery document')
    return encoded


def _read(filename, digest, byte_size, offset, *, kind='response'):
    path = Path(filename)
    _range(path, digest, byte_size, offset)
    with fao.read(path) as stream:
        encoded = file_pack.PackReader(stream, header=PACK_HEADER, max_bytes=MAX_BYTES,
                                      max_pack_bytes=MAX_BYTES).read(offset, byte_size, digest)
    return _decoded(path, digest, offset, encoded, kind)


def read(filename, digest, byte_size, offset):
    return json.loads(_read(filename, digest, byte_size, offset))['value']


class MetadataDeliveryFiles:
    """Managed response bytes for an injected metadata directory."""

    def __init__(self, root):
        self.root = Path(root)

    def retained(self):
        return retained_reader(self.root)

    def encode(self, value):
        return encode(value)

    def read_encoded(self, reference):
        return _read(*reference)

    def read(self, reference):
        return read(*reference)

    def publish(self, encoded):
        return next(publish_encoded(self.root, [encoded]))

    @contextmanager
    def write_reserved(self, identity, encoded):
        if not isinstance(encoded, bytes) or not 0 < len(encoded) <= MAX_BYTES:
            raise ValueError('Invalid encoded metadata delivery')
        path = record_path(self.root, identity)
        with fao.prepare(path, fao.Content(encoded, max_bytes=MAX_BYTES)) as pending:
            pending.publish()
            yield str(path), hashlib.sha256(encoded).hexdigest(), len(encoded), 0


def owns_file(conn, filename):
    """Check whether a committed metadata delivery owns one collector candidate."""
    return conn.execute('SELECT 1 FROM metadata_deliveries WHERE raw_filename=? LIMIT 1',
                        (str(filename),)).fetchone() is not None


def collect_orphans(conn):
    if conn.in_transaction:
        raise ValueError('Metadata cleanup requires an idle connection')
    root = directory(conn)
    if not root.exists():
        return 0
    reserve_writer(conn)
    try:
        with (root / '.readers.lock').open('a+b') as lock:
            unlock = fao._try_file_lock(lock, exclusive=True)
            if unlock is None:
                return 0
            try:
                removed = 0
                for path in chain(root.glob('*/*.json'), root.glob('*/.pending-*'),
                                  root.glob('by-id/*/*.json'), root.glob('by-id/*/.pending-*')):
                    check_cancellable_work()
                    if not owns_file(conn, path):
                        removed += fao.delete(path, missing_ok=True)
                return removed
            finally:
                unlock()
    finally:
        conn.rollback()
