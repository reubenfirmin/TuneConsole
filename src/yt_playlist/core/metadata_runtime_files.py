"""Metadata file ports and installed-format preparation adapters.

RuntimeMetadataFiles receives detached SQL receipt IDs and verifies their bytes.
Connection-based helpers retain the installed revision layout for explicit
preparation and recovery; normal runtime publication uses the injected file port.
"""
import hashlib
import json
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from contextlib import contextmanager, ExitStack
from pathlib import Path
import tempfile

from .evidence_ledger import canonical
from .activity import check_cancellable_work, WorkBudgetExceeded
from yt_playlist.core import fao, file_collection
from yt_playlist.core.file_collection import retained_reader
from yt_playlist.repos import metadata_runtime_revisions
from yt_playlist.repos.connection import database_filename
from . import metadata_file_contract as contract

MAX_BYTES = 8 * 1024 * 1024
KINDS = contract.KINDS


def root_for_database(path, memory_key):
    if path:
        path = Path(path).resolve()
        return path.with_name(path.name + '.metadata-runtime')
    return Path(tempfile.gettempdir()) / 'tuneconsole-metadata-runtime' / str(memory_key)


def directory(conn):
    path = database_filename(conn)
    return root_for_database(path, getattr(conn, '_policy_memory_key', id(conn)))


def relative(kind, owner, revision):
    if kind not in KINDS or not owner:
        raise ValueError('Unknown runtime metadata file owner')
    parts = []
    for key in owner:
        if type(key) is int and key > 0:
            parts.append(str(key))
        elif kind == 'native' and isinstance(key, str) and key:
            # The source's existing compound primary key can exceed a filesystem
            # component limit. Its deterministic encoding is never stored in SQL.
            parts.append(hashlib.sha256(key.encode()).hexdigest())
        else:
            raise ValueError('Invalid runtime metadata primary key')
    if type(revision) is int and revision >= 0:
        name = str(revision)
    elif type(revision) is float and revision == revision and abs(revision) < float('inf'):
        name = revision.hex()
    else:
        raise ValueError('Invalid runtime metadata revision')
    return Path(kind, parts[0][-2:].zfill(2), *parts, name + '.json')


def _prepared(conn, kind, owner, revision, data):
    if not conn.in_transaction:
        raise RuntimeError('Runtime metadata publication requires a writer transaction')
    current = metadata_runtime_revisions.current_revision(conn, kind, owner)
    return _prepared_at(directory(conn), kind, owner, revision, data, current_revision=current)


def _prepared_at(root, kind, owner, revision, data, *, current_revision=None):
    body = {'format': 1, 'kind': kind, 'owner': list(owner), 'revision': revision, 'data': data}
    encoded = canonical({'body': body, 'sha256': hashlib.sha256(canonical(body)).hexdigest()})
    if len(encoded) > MAX_BYTES:
        raise ValueError('Runtime metadata document exceeds its byte budget')
    path = Path(root) / relative(kind, owner, revision)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        old = fao.read(path, max_bytes=MAX_BYTES).bytes
    except FileNotFoundError:
        old = None
    if old is not None:
        if old == encoded:
            # An identical orphan can be reused after a rolled-back SQL write.
            return path, None
        # A failed transaction may leave its next revision on disk. Only a
        # committed/current revision is immutable; no snapshot owns an orphan.
        if current_revision is not None and revision <= current_revision:
            raise ValueError('Runtime metadata revision cannot change its content')
    return path, encoded


def publish(conn, kind, owner, revision, data):
    path, encoded = _prepared(conn, kind, owner, revision, data)
    # The owner's SQL reservation fences this revision's publication.
    if encoded is not None:
        fao.write(path, encoded)
    return path


class RuntimeMetadataFiles:
    """Read and publish metadata selected by explicit SQL identities and revisions."""

    def __init__(self, root):
        self.root = Path(root)
        self._alternatives_gc = None

    def retained(self):
        return retained_reader(self.root)

    describe = staticmethod(contract.describe)

    @contextmanager
    def write_reserved(self, records):
        with ExitStack() as retained:
            for record in records:
                encoded = contract.encode(record['kind'], record['owner'], record['revision'], record['data'])
                if len(encoded) != record['size'] or hashlib.sha256(encoded).hexdigest() != record['digest']:
                    raise ValueError('Runtime metadata document changed after reservation')
                pending = retained.enter_context(fao.prepare(contract.record_path(self.root, record['file_id']),
                    fao.Content(encoded, max_bytes=MAX_BYTES)))
                pending.publish()
            yield

    def publish(self, kind, owner, revision, data, *, current_revision=None):
        path, encoded = _prepared_at(self.root, kind, owner, revision, data,
                                     current_revision=current_revision)
        if encoded is not None:
            fao.write(path, encoded)
        return path

    def read(self, kind, owner, revision, *, missing=False, reference=None):
        return read_at(self.root, kind, owner, revision, missing=missing, reference=reference)

    def collecting(self):
        from .file_collection import collector
        return collector(self.root)

    def delete_reserved(self, identities):
        return sum(fao.delete(contract.record_path(self.root, identity), missing_ok=True) for identity in identities)

    def delete_expired_or_missing_reserved(self, identities, cutoff):
        deleted = 0
        removable = []
        for identity in identities:
            path = contract.record_path(self.root, identity)
            try:
                st = path.stat()
            except FileNotFoundError:
                removable.append(identity)
                continue
            if st.st_mtime > cutoff:
                continue
            try:
                info = fao.read(path).info
            except FileNotFoundError:
                removable.append(identity)
                continue
            if info.mtime_ns / 1e9 > cutoff:
                continue
            try:
                if fao.delete(path, expected=info.identity, missing_ok=True):
                    deleted += 1
                    removable.append(identity)
                elif not path.exists():
                    removable.append(identity)
            except fao.FileChanged:
                continue
        return deleted, removable

    def close(self):
        if self._alternatives_gc is not None:
            self._alternatives_gc[1].close()
            self._alternatives_gc = None

    def collect_orphan_alternatives(self, conn, shard, now, *, budget=128):
        """Collect only abandoned publications, never a provider's current answer."""
        removed = 0
        for _ in range(budget):
            if self._alternatives_gc is None or self._alternatives_gc[0] != shard:
                self.close()
                self._alternatives_gc = shard, _walk_alternatives(self.root / 'alternatives' / str(shard).zfill(2))
            try:
                entry, depth = next(self._alternatives_gc[1])
            except StopIteration:
                self.close()
                shard = (shard + 1) % 100
                continue
            if depth != 2 or not entry.name.endswith('.json') or not entry.is_file(follow_symlinks=False):
                continue
            try:
                at = float.fromhex(entry.name[:-5])
            except ValueError:
                continue
            # A recent orphan can still belong to a writer whose SQL commit has
            # not finished. The grace period does not expire committed evidence.
            cutoff = now - file_collection.ORPHAN_GRACE_SECONDS
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if st.st_mtime <= cutoff and not owns_file(conn, entry.path):
                removed += fao.delete(entry.path, missing_ok=True)
        return removed, shard

    def prune_revisions(self, kind, owner, keep, *, budget=128):
        parent = (self.root / relative(kind, owner, keep[0])).parent
        removed = 0
        if not parent.exists():
            return 0
        for index, path in enumerate(parent.iterdir()):
            if index == budget:
                break
            if path.suffix == '.json' and path.stem.isdecimal() and int(path.stem) not in keep:
                removed += fao.delete(path, missing_ok=True)
        return removed


def _walk_alternatives(root, depth=0):
    import os
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                yield entry, depth
                if depth < 2 and entry.is_dir(follow_symlinks=False):
                    yield from _walk_alternatives(entry.path, depth + 1)
    except FileNotFoundError:
        return


def publish_many(conn, documents):
    """Durably write at most 128 documents before the caller commits SQL.

    Owner checks and encoding stay on the SQLite thread. Four file writers
    overlap durable I/O, holding at most 8 MiB of pending encoded documents.
    Every writer has stopped before this call returns or raises.
    """
    if not conn.in_transaction:
        raise RuntimeError('Runtime metadata publication requires a writer transaction')

    pending, size, seen = deque(), 0, set()
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix='metadata-files') as pool:
        for count, document in enumerate(documents, 1):
            check_cancellable_work()
            if count > 128:
                raise ValueError('Runtime metadata batch exceeds its document budget')
            if len(pending) == 4:
                future, length = pending.popleft()
                future.result()
                size -= length
            path, encoded = _prepared(conn, *document)
            if path in seen:
                raise ValueError('Runtime metadata batch repeats a revision')
            seen.add(path)
            if encoded is None:
                continue
            while pending and size + len(encoded) > MAX_BYTES:
                future, length = pending.popleft()
                future.result()
                size -= length
            future = pool.submit(copy_context().run, fao.write, path, encoded)
            pending.append((future, len(encoded)))
            size += len(encoded)
        for future, _ in pending:
            future.result()


def read(conn, kind, owner, revision, *, missing=False, max_bytes=MAX_BYTES):
    from yt_playlist.repos import metadata_file_writes
    return read_at(directory(conn), kind, owner, revision, missing=missing, max_bytes=max_bytes,
                   reference=metadata_file_writes.reference(conn, kind, owner, revision))


def reference_path(conn, kind, owner, revision):
    from yt_playlist.repos import metadata_file_writes
    reference = metadata_file_writes.reference(conn, kind, owner, revision)
    root = directory(conn)
    return contract.record_path(root, reference[0]) if reference else root / relative(kind, owner, revision)


def read_at(root, kind, owner, revision, *, missing=False, max_bytes=MAX_BYTES, reference=None):
    """Read a SQL-selected document using an injected directory and primary keys."""
    path = contract.record_path(root, reference[0]) if reference is not None else Path(root) / relative(kind, owner, revision)
    if reference is not None and (type(reference[2]) is not int or not 0 < reference[2] <= min(max_bytes, MAX_BYTES)):
        raise WorkBudgetExceeded('Runtime metadata document exceeds its byte budget')
    limit = min(max_bytes, MAX_BYTES)
    expected_digest = reference[1] if reference is not None else None
    try:
        with fao.read(path, max_bytes=limit, digest=expected_digest) as stream:
            encoded = stream.read(limit + 1)
    except FileNotFoundError:
        if missing:
            return None
        raise ValueError('Missing runtime metadata document: ' + str(path)) from None
    except fao.FileBudgetExceeded as exc:
        raise WorkBudgetExceeded('Runtime metadata document exceeds its byte budget') from exc
    except fao.CorruptFile as exc:
        raise ValueError('Runtime metadata file differs from its SQL receipt') from exc
    if len(encoded) > limit:
        raise WorkBudgetExceeded('Runtime metadata document exceeds its byte budget')
    if reference is not None and len(encoded) != reference[2]:
        raise ValueError('Runtime metadata file differs from its SQL receipt')
    return _verified_data(encoded, kind, owner, revision)


def _verified_data(encoded, kind, owner, revision):
    document = json.loads(encoded)
    body = document.get('body') if isinstance(document, dict) else None
    if (not isinstance(body, dict) or set(document) != {'body', 'sha256'}
            or body.get('format') != 1 or body.get('kind') != kind
            or body.get('owner') != list(owner) or body.get('revision') != revision
            or hashlib.sha256(canonical(body)).hexdigest() != document['sha256']):
        raise ValueError('Runtime metadata document differs from its owner or checksum')
    return body['data']


def references(conn):
    """Current serving/model facts and retained manual decisions, under a snapshot."""
    yield from active_references(conn)


def active_references(conn, *, choice_relation=None):
    return metadata_runtime_revisions.active_references(conn, choice_relation=choice_relation)


def owns_file(conn, filename):
    """Keep committed heads/history; collect valid ownerless documents after grace.

    Caller holds the domain snapshot fence and a SQL writer reservation.
    Inspect one bounded document because native source keys are hashed in paths.
    Unknown or damaged evidence is retained rather than guessed to be orphaned.
    Prepared inactive heads have the same ownership rules as active heads.
    """
    identity = contract.record_id(filename)
    if identity is not None:
        from yt_playlist.repos import metadata_file_writes
        return metadata_file_writes.retains(conn, identity)
    try:
        encoded = fao.read(filename, max_bytes=MAX_BYTES).bytes
        body = json.loads(encoded)['body']
        kind, owner, revision = body['kind'], body['owner'], body['revision']
        if not isinstance(owner, list) or len(owner) != (2 if kind == 'alternatives' else 1):
            return True
        if Path(filename).resolve() != (directory(conn) / relative(kind, owner, revision)).resolve():
            return True
        _verified_data(encoded, kind, owner, revision)
    except (ValueError, KeyError, TypeError):
        return True
    current = metadata_runtime_revisions.current_revision(conn, kind, owner)
    if current is None:
        return False
    return 1 <= revision <= current if kind == 'choices' else current == revision
