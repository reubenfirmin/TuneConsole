"""Exact binary embedding chunks and typed canonical subject heads (#694)."""
from yt_playlist.core import file_paths
import hashlib
import struct
from contextlib import contextmanager
from pathlib import Path

from . import fao, file_collection
from .embedding_paths import record_path, record_id
from yt_playlist.repos.embedding_file_references import available, publish_prepared, selected_documents

MAX_ROWS = 128
MAX_BYTES = 8 * 1024 * 1024
HEADER = struct.Struct('>16sII')
MAGIC = b'TC-embedding-1'.ljust(16, b'\0')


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
    from pathlib import Path
    if isinstance(publication, tuple) and len(publication) == 2:
        digest, identity = publication
        if not isinstance(digest, bytes) or len(digest) != 32:
            raise ValueError('Invalid embedding integrity digest')
        return record_path(kind, identity)
    if kind not in ('recording', 'artist') or not isinstance(publication, bytes) or len(publication) != 32:
        raise ValueError('Invalid embedding publication')
    digest = publication.hex()
    return Path(kind, digest[:2], digest + '.bin')


def load_many(conn, kind, rows):
    return _load_many(directory(conn), kind, rows)


def _load_many(root, kind, rows):
    """Read each selected chunk once, restoring the caller's original order."""
    result, chunks = [], {}
    for key, vector, dimensions, publication, position in rows:
        result.append([key, vector])
        if publication is not None:
            chunks.setdefault(publication, []).append((len(result)-1, dimensions, position))
    for publication, positions in chunks.items():
        path = root / relative(kind, publication)
        digest = publication[0] if isinstance(publication, tuple) else publication
        digest_hex = digest.hex() if isinstance(digest, (bytes, bytearray)) else digest
        try:
            raw = fao.read(path, max_bytes=MAX_BYTES, digest=digest_hex).bytes
        except fao.CorruptFile as exc:
            raise fao.CorruptFile('Embedding chunk differs from its publication') from exc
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
        fao.write(root / relative(kind, publication), raw)
        for position, (subject, vector, built, order) in enumerate(batch):
            result.append((subject, dimensions, publication, position, order, built))
    return tuple(result)


def publish(conn, kind, space, version, dimensions, rows):
    """Rows are canonical (subject, exact bytes, built time, insertion order)."""
    if not conn.in_transaction:
        raise RuntimeError('Embedding file publication requires a writer reservation')
    publish_prepared(conn, kind, space, version, prepare(conn, kind, dimensions, rows))


def references(conn):
    for kind, publication, file_id in selected_documents(conn):
        yield directory(conn) / relative(kind, (publication, file_id) if file_id is not None else publication)


@contextmanager
def _garbage(files, before, *, limit, state=None):
    if type(limit) is not int or not 1 <= limit <= 512:
        raise ValueError('Embedding collection budget must be 1 to 512')
    def shard(name):
        return len(name) == 2 and all(c in '0123456789abcdef' for c in name)
    with file_collection.collection(files, files.root, name='.collect.json', valid_shard=shard,
            prefixes=('recording', 'artist', 'recording/by-id', 'artist/by-id')) as work, \
            file_collection.collector(files.root) as admitted:
        if not admitted:
            if state is not None:
                state['blocked'] = True
            yield iter(())
            return
        work.finished = False
        def candidates():
            for _ in range(limit):
                path = work.next()
                if work.finished:
                    return
                if path is None:
                    continue
                identity = record_id(path)
                parts = path.relative_to(files.root).parts
                if identity is not None:
                    reference = identity
                elif (len(parts) == 3 and path.suffix == '.bin' and len(path.stem) == 64
                        and shard(path.parent.name) and path.stem[:2] == path.parent.name
                        and all(c in '0123456789abcdef' for c in path.stem)):
                    reference = bytes.fromhex(path.stem)
                else:
                    continue
                try:
                    if path.stat().st_mtime > before:
                        continue
                    info = fao.read(path, max_bytes=MAX_BYTES).info
                except (FileNotFoundError, fao.FileChanged):
                    continue
                if info.mtime_ns / 1e9 <= before:
                    yield parts[0], reference, path, info
            if state is not None and not work.finished:
                state['more'] = True
        yield candidates()
        work.save()
