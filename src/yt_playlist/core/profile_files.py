"""Bounded immutable musical-profile publications, with typed current heads (#693)."""
from yt_playlist.core import file_collection, file_paths
import hashlib
import json
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from itertools import batched, groupby
from pathlib import Path
from threading import RLock

from . import fao, file_pack
from .evidence_ledger import canonical
from .activity import WorkBudgetExceeded, check_cancellable_work
from .profile_paths import record_id, record_path
from yt_playlist.repos import profile_file_references
from yt_playlist.repos.profile_file_references import KINDS, identity as _identity, install_references, reference_rows

MAX_ROWS = file_pack.MAX_ROWS
MAX_BYTES = file_pack.MAX_BYTES
_CHUNK_BYTES = 16 * 1024 * 1024
_CHUNKS = OrderedDict()
_CHUNK_LOCK = RLock()


class Cache(dict):
    """At most two decoded chunks and 32 MiB decompression per caller page."""
    def __init__(self, work_bytes=32 * 1024 * 1024):
        super().__init__()
        self.remaining = work_bytes


class ProfileFiles:
    def __init__(self, root):
        self.root = Path(root)

    def retained(self):
        from .file_collection import retained_reader
        return retained_reader(self.root)

    def _original(self, kind, reference, cache):
        _, identity, publication, size, version, digest = reference[:6]
        value = _chunk_at(self.root, kind, publication, cache).get(str(identity))
        if (not isinstance(value, dict) or set(value) != {'body', 'version', 'digest'}
                or not isinstance(value['body'], str) or (value['version'], value['digest']) != (version, digest)
                or len(value['body'].encode()) != size
                or hashlib.sha256(value['body'].encode()).hexdigest() != digest):
            raise fao.CorruptFile('Musical profile differs from its exact head')
        return value['body']

    @staticmethod
    def describe(kind, values):
        """Encode bounded exact profile packs before SQL reservation."""
        if kind not in KINDS:
            raise ValueError('Invalid profile kind')
        def entries():
            for key, identity, raw, version, digest in values:
                if not isinstance(raw, str) or hashlib.sha256(raw.encode()).hexdigest() != digest:
                    raise ValueError('Musical-profile body differs from its digest')
                json.loads(raw)
                record = {'body': raw, 'version': version, 'digest': digest}
                # One comma per entry, with the spare comma removed from overhead.
                size = len(canonical({str(identity): record})) - 1
                yield (key, identity, raw, version, digest), record, size

        overhead = len(canonical({'format': 'musical-profile-1', 'kind': kind, 'profiles': {}})) - 1
        packs = []
        for entries_batch in file_pack.batches(entries(), size=lambda entry: entry[2],
                max_rows=MAX_ROWS, max_bytes=MAX_BYTES, overhead=overhead):
            batch, records, originals = [], {}, []
            for original, record, _size in entries_batch:
                key, identity, raw, version, digest = original
                if str(identity) in records:
                    raise ValueError('Duplicate profile owner')
                records[str(identity)] = record
                batch.append((key, identity, len(raw.encode()), version, digest))
                originals.append(original)
            encoded = canonical({'format': 'musical-profile-1', 'kind': kind, 'profiles': records})
            file_pack.validate(encoded, len(batch), max_bytes=MAX_BYTES, max_rows=MAX_ROWS)
            publication = hashlib.sha256(encoded).digest()
            packs.append({'kind': kind, 'raw': encoded, 'digest': publication, 'size': len(encoded),
                          'values': tuple(originals), 'rows': tuple(batch)})
        return packs

    def write_reserved(self, records):
        references = []
        with self.retained(), ExitStack() as leases:
            for record in records:
                expected = self.describe(record['kind'], record['values'])
                if len(expected) != 1 or any(record[name] != expected[0][name]
                                            for name in ('raw', 'digest', 'size', 'rows')):
                    raise ValueError('Profile pack changed after reservation')
                path = self.root / record_path(record['kind'], record['file_id'])
                pending = leases.enter_context(fao.prepare(path, fao.Content(record['raw'], max_bytes=MAX_BYTES)))
                pending.publish()
                references.extend((key, owner, record['digest'], size, version, digest,
                                   record['file_id'], record['size'])
                                  for key, owner, size, version, digest in record['rows'])
        return references

    def garbage(self, before, *, limit=256, state=None):
        return _garbage(self, before, limit=limit, state=state)

    @staticmethod
    def remove(path, info):
        return fao.delete(path, expected=info.identity, missing_ok=True)

    def read_ordered_pages(self, kind, rows):
        """Read selected recording heads in file order, with the usual page bounds."""
        ordered = sorted(rows, key=_head_order)
        for _, group in groupby(ordered, key=_head_order):
            for page in batched(group, 512):
                check_cancellable_work()
                for bounded in file_pack.batches(page, size=_head_size, max_rows=512):
                    yield self.read_page(kind, bounded)

    def read_page(self, kind, rows, *, max_bytes=MAX_BYTES):
        """Decode detached exact heads, bounded by logical and chunk work bytes."""
        rows = list(rows)
        sizes = []
        for key, raw, version, digest, identity, publication, byte_size in rows:
            if not raw and publication is None:
                raise fao.CorruptFile('Required musical-profile file head is missing')
            sizes.append(len(raw.encode()) if raw else byte_size)
        if sum(sizes) > max_bytes:
            raise WorkBudgetExceeded('Musical profile page exceeds byte budget')
        cache, result = Cache(), {}
        # Corpus order interleaves profiles from many publications. Decode each
        # chunk once per page while retaining the same two-chunk/byte bounds.
        for key, raw, version, digest, identity, publication, byte_size in sorted(rows, key=_head_order):
            if not raw:
                value = _chunk_at(self.root, kind, publication, cache).get(str(identity))
                if (not isinstance(value, dict) or set(value) != {'body', 'version', 'digest'}
                        or not isinstance(value['body'], str) or (value['version'], value['digest']) != (version, digest)
                        or len(value['body'].encode()) != byte_size
                        or hashlib.sha256(value['body'].encode()).hexdigest() != digest):
                    raise fao.CorruptFile('Musical profile differs from its exact head')
                raw = value['body']
            result[key] = json.loads(raw)
        return result


def _head_order(row):
    publication = row[5]
    return publication if isinstance(publication, tuple) else (publication or b'', 0)


def _head_size(row):
    return len(row[1].encode()) if row[1] else max(1, row[6] or 0)


def directory(conn):
    return file_paths.directory(conn, 'profiles')


def relative(kind, publication):
    if isinstance(publication, tuple) and len(publication) == 2:
        return record_path(kind, publication[1])
    if kind not in KINDS or not isinstance(publication, bytes) or len(publication) != 32:
        raise ValueError('Invalid profile publication identity')
    digest = publication.hex()
    return Path(kind, digest[:2], digest + '.json')


def _physical_identity(path):
    value = path.stat()
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _chunk_at(root, kind, publication, cache):
    identity = kind, publication
    if cache is not None and identity in cache:
        return cache[identity]
    path = root / relative(kind, publication)
    physical = _physical_identity(path)
    identity_key = (str(path), publication, physical)
    cached_entry = None
    if isinstance(cache, Cache):
        with _CHUNK_LOCK:
            cached_entry = _CHUNKS.get(identity_key)
            if cached_entry is not None:
                _CHUNKS.move_to_end(identity_key)
    if cached_entry is not None:
        profiles, logical = cached_entry
        if isinstance(cache, Cache):
            cache.remaining -= logical
            if cache.remaining < 0:
                raise WorkBudgetExceeded('Musical-profile page exceeds decompression work budget')
    else:
        digest = publication[0] if isinstance(publication, tuple) else publication
        digest_hex = digest.hex() if isinstance(digest, (bytes, bytearray)) else digest
        max_allowed = min(MAX_BYTES, cache.remaining) if isinstance(cache, Cache) else MAX_BYTES
        try:
            encoded = fao.read(path, max_bytes=max_allowed, digest=digest_hex).bytes
        except fao.FileBudgetExceeded as exc:
            if isinstance(cache, Cache) and cache.remaining < MAX_BYTES:
                raise WorkBudgetExceeded('Musical-profile page exceeds decompression work budget') from exc
            raise
        except fao.CorruptFile as exc:
            raise fao.CorruptFile('Musical-profile chunk differs from its publication') from exc
        logical = len(encoded)
        if isinstance(cache, Cache):
            cache.remaining -= logical
            if cache.remaining < 0:
                raise WorkBudgetExceeded('Musical-profile page exceeds decompression work budget')
        value = json.loads(encoded)
        if (not isinstance(value, dict) or set(value) != {'format', 'kind', 'profiles'}
                or value['format'] != 'musical-profile-1' or value['kind'] != kind
                or not isinstance(value['profiles'], dict) or not 0 < len(value['profiles']) <= MAX_ROWS):
            raise fao.CorruptFile('Invalid musical-profile chunk')
        file_pack.validate(encoded, len(value['profiles']), max_bytes=MAX_BYTES, max_rows=MAX_ROWS)
        profiles = value['profiles']
        # Retain verified decoded profiles keyed by physical file identity.
        # A changed/missing file is checked again even when its SQL head stayed
        # the same. Ordinary single-record reads do not fill this page cache.
        if isinstance(cache, Cache) and _physical_identity(path) == physical:
            with _CHUNK_LOCK:
                _CHUNKS[identity_key] = (profiles, logical)
                while sum(item[1] for item in _CHUNKS.values()) > _CHUNK_BYTES or len(_CHUNKS) > 128:
                    _CHUNKS.popitem(last=False)
    if cache is not None:
        while len(cache) >= 2:
            del cache[next(iter(cache))]
        cache[identity] = profiles
    return profiles


def read(conn, kind, key, *, cache=None, max_bytes=MAX_BYTES):
    rows = reference_rows(conn, kind, (key,))
    if not rows:
        return None
    _, raw, version, digest, identity, publication, byte_size = rows[0]
    if not raw and publication is None:
        raise fao.CorruptFile('Required musical-profile file head is missing')
    if (len(raw.encode()) if raw else byte_size) > max_bytes:
        raise fao.FileBudgetExceeded('Musical profile exceeds its logical byte budget')
    return raw or ProfileFiles(directory(conn))._original(
        kind, (key, identity, publication, byte_size, version, digest), cache)


def read_page(conn, kind, keys, *, max_bytes=MAX_BYTES):
    """Resolve exact heads together and decode each immutable chunk once.

    Keep the same logical and decompression bounds as individual profile reads.
    Grouping by publication also avoids evicting and reopening the same chunk
    when identity-key order interleaves several publications.
    """
    return ProfileFiles(directory(conn)).read_page(kind, reference_rows(conn, kind, keys), max_bytes=max_bytes)


def publish(conn, kind, values):
    """Publish bodies durably, then point already-written SQL heads at them."""
    if not conn.in_transaction:
        raise RuntimeError('Profile publication requires the writer reservation')
    values = list(values)
    # Explicit offline conversion retains the installed hash format. Runtime
    # controllers use committed record IDs before touching the file port.
    references = []
    for record in ProfileFiles.describe(kind,
            [(key, _identity(conn, kind, key), raw, version, digest) for key, raw, version, digest in values]):
        fao.write(directory(conn) / relative(kind, record['digest']), record['raw'])
        references.extend((key, owner, record['digest'], size, version, digest)
                          for key, owner, size, version, digest in record['rows'])
    install_references(conn, kind, references)


def available(conn):
    return profile_file_references.available(conn)


def references(conn):
    root = directory(conn)
    for kind, digest, file_id in profile_file_references.selected_documents(conn):
        yield root / relative(kind, (digest, file_id) if file_id is not None else digest)


@contextmanager
def _garbage(files, before, *, limit, state=None):
    if type(limit) is not int or not 1 <= limit <= 512:
        raise ValueError('Profile collection budget must be 1 to 512')
    def shard(name):
        return len(name) == 2 and all(c in '0123456789abcdef' for c in name)
    # The installed cursor stores a numeric kind/shard index. The new traversal
    # covers both layouts and starts its own cursor rather than reinterpreting it.
    with file_collection.collection(files, files.root, name='.collection-v2.json', valid_shard=shard,
            prefixes=('recording', 'source', 'recording/by-id', 'source/by-id')) as work, \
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
                elif (len(parts) == 3 and path.suffix == '.json' and len(path.stem) == 64
                        and shard(path.parent.name) and path.stem[:2] == path.parent.name
                        and all(c in '0123456789abcdef' for c in path.stem)):
                    reference = bytes.fromhex(path.stem)
                else:
                    continue
                try:
                    if path.stat().st_mtime > before:
                        continue
                    info = fao.read(path, max_bytes=MAX_BYTES).info
                    if info.mtime_ns / 1e9 <= before:
                        yield parts[0], reference, path, info
                except (FileNotFoundError, fao.FileChanged):
                    continue
            if state is not None and not work.finished:
                state['more'] = True
        yield candidates()
        work.save()
