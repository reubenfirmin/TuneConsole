"""Exact binary embedding chunks and typed canonical subject heads (#694)."""
from collections import OrderedDict
import hashlib
import os
import struct
import threading
from pathlib import Path

from yt_playlist.core import fao, file_collection, file_paths
from yt_playlist.repos.embedding_file_references import available, publish_prepared, selected_documents

MAX_ROWS = 128
MAX_BYTES = 8 * 1024 * 1024
HEADER = struct.Struct('>16sII')
MAGIC = b'TC-embedding-1'.ljust(16, b'\0')
_CHUNK_CACHE_LOCK = threading.Lock()
_CHUNK_CACHE: OrderedDict[tuple, bytes] = OrderedDict()
_CHUNK_CACHE_MAX = 4096


class EmbeddingFiles:
    def __init__(self, root):
        self.root = Path(root)

    def retained(self):
        return file_collection.retained_reader(self.root)

    def read_many(self, kind, rows):
        return _load_many(self.root, kind, rows)

    def write(self, kind, dimensions, rows):
        return _prepare(self.root, kind, dimensions, rows)

    def garbage(self, before, *, limit=256, state=None):
        return _garbage(self, before, limit=limit, state=state)

    @staticmethod
    def remove(path, info):
        return fao.delete(path, expected=info.identity, missing_ok=True)


def directory(conn):
    return file_paths.directory(conn, 'embeddings')


def relative(kind, publication):
    if kind not in ('recording', 'artist') or not isinstance(publication, bytes) or len(publication) != 32:
        raise ValueError('Invalid embedding publication')
    digest = publication.hex()
    return Path(kind, digest[:2], digest + '.bin')


def load_many(conn, kind, rows):
    return _load_many(directory(conn), kind, rows)


def _read_chunk(path, publication):
    cache_key = None
    try:
        st = os.stat(path)
        cache_key = (str(path), publication, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        with _CHUNK_CACHE_LOCK:
            cached = _CHUNK_CACHE.get(cache_key)
            if cached is not None:
                _CHUNK_CACHE.move_to_end(cache_key)
                return cached
    except OSError:
        cache_key = None
    try:
        raw = fao.read(path, max_bytes=MAX_BYTES, digest=publication.hex()).bytes
    except fao.CorruptFile as exc:
        raise fao.CorruptFile('Embedding chunk differs from its publication') from exc
    if cache_key is not None:
        with _CHUNK_CACHE_LOCK:
            _CHUNK_CACHE[cache_key] = raw
            _CHUNK_CACHE.move_to_end(cache_key)
            while len(_CHUNK_CACHE) > _CHUNK_CACHE_MAX:
                _CHUNK_CACHE.popitem(last=False)
    return raw


def _load_many(root, kind, rows):
    """Read each selected chunk once, restoring the caller's original order."""
    result, chunks = [], {}
    for key, vector, dimensions, publication, position in rows:
        result.append([key, vector])
        if publication is not None:
            chunks.setdefault(publication, []).append((len(result)-1, dimensions, position))
    for publication, positions in chunks.items():
        path = root / relative(kind, publication)
        raw = _read_chunk(path, publication)
        if len(raw) < HEADER.size:
            raise fao.CorruptFile('Embedding chunk differs from its publication')
        magic, count, dimensions = HEADER.unpack(raw[:HEADER.size])
        if magic != MAGIC or not 0 < count <= MAX_ROWS or len(raw) != HEADER.size + count * dimensions * 4:
            raise fao.CorruptFile('Invalid embedding binary chunk')
        for index, expected, position in positions:
            if dimensions != expected or not 0 <= position < count:
                raise fao.CorruptFile('Embedding position differs from its head')
            offset = HEADER.size + position * dimensions * 4
            result[index][1] = raw[offset:offset + dimensions * 4]
    return [tuple(row) for row in result]


def prepare(conn, kind, dimensions, rows):
    return _prepare(directory(conn), kind, dimensions, rows)


def _encoded(dimensions, rows):
    rows = list(rows)
    if type(dimensions) is not int or not 0 < dimensions <= (MAX_BYTES-HEADER.size)//4:
        raise ValueError('Embedding dimensions exceed the chunk byte budget')
    batch_rows = min(MAX_ROWS,(MAX_BYTES-HEADER.size)//(dimensions*4))
    for offset in range(0, len(rows), batch_rows):
        batch = tuple(rows[offset:offset + batch_rows])
        if any(not isinstance(vector, bytes) or len(vector) != dimensions * 4 for _, vector, _, _ in batch):
            raise ValueError('Embedding bytes differ from the declared dimensions')
        raw = HEADER.pack(MAGIC, len(batch), dimensions) + b''.join(row[1] for row in batch)
        yield batch, raw


def _prepare(root, kind, dimensions, rows):
    """Publish immutable packs addressed by their content digest."""
    result = []
    for batch, raw in _encoded(dimensions, rows):
        publication = hashlib.sha256(raw).digest()
        path = root / relative(kind, publication)
        reused = False
        try:
            if path.stat().st_size > 0:
                # Refresh mtime so retention's grace window protects the reused
                # content-addressed pack until SQL publication commits its reference.
                os.utime(path, None)
                reused = True
        except OSError:
            pass
        if not reused:
            fao.write(path, raw)
        for position, (subject, vector, built, order) in enumerate(batch):
            result.append((subject, dimensions, publication, position, order, built))
    return tuple(result)


def publish(conn, kind, space, version, dimensions, rows):
    """Rows are canonical (subject, exact bytes, built time, insertion order)."""
    if not conn.in_transaction:
        raise RuntimeError('Embedding file publication requires a writer reservation')
    publish_prepared(conn, kind, space, version, prepare(conn, kind, dimensions, rows))


def references(conn):
    for kind, publication in selected_documents(conn):
        yield directory(conn) / relative(kind, publication)


def _garbage(files, before, *, limit, state=None):
    def classify(path):
        if not file_paths.is_hex_id(path.stem, 64):
            return None
        kind = path.parent.parent.name
        digest = bytes.fromhex(path.stem)
        if path != files.root / relative(kind, digest):
            return None
        info = file_collection.read_aged_info(path, before, max_bytes=MAX_BYTES)
        return (kind, digest, path, info) if info is not None else None

    return file_collection.scan_garbage(
        files, files.root, name='.collect.json', valid_shard=file_paths.is_shard_dir,
        prefixes=('recording', 'artist'),
        limit=limit, state=state, budget_error='Embedding collection budget must be 1 to 512',
        classify=classify)
