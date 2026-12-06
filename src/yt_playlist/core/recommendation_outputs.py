"""Bounded opaque output files owned directly by recommendation publications."""
import hashlib
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
import tempfile
import time
from contextlib import contextmanager

from . import fao, file_collection, packed_documents
from yt_playlist.repos import recommendation_output_records
from yt_playlist.repos.recommendation_output_records import (
    AUTOTUNE_OWNER, AUTOTUNE_SETTING, AUTOTUNE_SURFACE, OUTPUT_OWNERS, PUBLICATION_TABLES,
    RADIO_SEED_OWNER, RADIO_SEED_SETTING, RADIO_SEED_SURFACE, REPORT_OWNER, REPORT_PARTS, SAVED_OUTPUTS,
    autotune_reference, protected_saved,
    saved_reference,
)
from yt_playlist.repos.sqlite_lifecycle import begin_write, database_path
from .activity import check_cancellable_work
from .evidence_ledger import _sync_directory
from .recommendation_content import (
    FORMAT, MAX_BYTES, decode as _decode, decode_json, encode, read,
    record_id, record_path,
)

def root_for_database(path, memory_key):
    if path:
        database = Path(path).resolve()
        return database.with_name(database.name + '.recommendations')
    return Path(tempfile.gettempdir()) / 'tuneconsole-recommendations' / memory_key


def directory(conn):
    path = database_path(conn)
    return root_for_database(path, getattr(conn, '_policy_memory_key', str(id(conn))))


def publish(root, encoded, *, age=None):
    if not isinstance(encoded, bytes) or len(encoded) > MAX_BYTES:
        raise ValueError('Invalid prepared output bytes')
    digest = hashlib.sha256(encoded).hexdigest()
    # Validate the exact bytes before exposing a durable path to an SQL owner.
    _decode(encoded)
    return packed_documents.publish_encoded(root, encoded, digest, age=age), digest, len(encoded)


@dataclass(frozen=True)
class CollectionProgress:
    checked: int = 0
    files: int = 0
    byte_size: int = 0
    pending: bool = False
    blocked: bool = False
    removed_ids: tuple[int, ...] = ()


class OrphanCollector:
    """Keep a finite file batch across retries, without loading all SQL owners.

    The writer reservation covers current owners and in-flight file publishers;
    the exclusive lifetime lock covers older readers and concurrent backups.
    Restarting a sweep is safe: changed directories are synced before releasing
    protection, including when a batch is interrupted.
    """
    def __init__(self, root, *, owners=None):
        self.root = Path(root)
        self.owners = tuple((owner, 'filename') for owner in OUTPUT_OWNERS) if owners is None else tuple(owners)
        self.paths = file_collection.walk_entries(self.root, max_depth=2)
        self.batch = None
        self._batch_entries = 0
        self.removed = self.byte_size = 0
        self.removed_ids = []
        self._collecting = False
        self._batch_limit = 256

    def close(self):
        self.paths.close()
        self.batch = None
        self._batch_entries = 0

    @contextmanager
    def candidates(self, *, limit=256):
        if not 1 <= limit <= 512:
            raise ValueError('Invalid prepared output collection batch')
        self._batch_limit = limit
        if self.batch is None:
            entries = list(islice(self.paths, limit))
            self._batch_entries = len(entries)
            self.batch = [path for path in entries if path is not None and path.suffix == '.json']
        if not self._batch_entries:
            yield []
            return
        with (self.root / '.readers.lock').open('a+b') as stream:
            unlock = fao._try_file_lock(stream, exclusive=True)
            if unlock is None:
                yield None
                return
            try:
                self._collecting = True
                yield [str(path) for path in self.batch]
            finally:
                self._collecting = False
                unlock()

    def remove_unowned(self, owned, *, now=None):
        if not self._batch_entries:
            self.close()
            return CollectionProgress()
        if not self._collecting:
            raise RuntimeError('Prepared output collection requires its file protection')
        cutoff = (time.time() if now is None else now) - file_collection.ORPHAN_GRACE_SECONDS
        changed = set()
        try:
            for path in self.batch:
                check_cancellable_work()
                if str(path) not in owned:
                    try:
                        identity = record_id(path)
                        if identity is not None and path.stat().st_mtime > cutoff:
                            continue
                        info = fao.read(path).info
                        if identity is not None and info.mtime_ns / 1e9 > cutoff:
                            continue
                        length = info.compressed_bytes
                        if not fao.delete(path, expected=info.identity, missing_ok=True):
                            continue
                    except (FileNotFoundError, fao.FileChanged):
                        continue
                    changed.add(path.parent)
                    self.removed += 1
                    self.byte_size += length
                    if identity is not None:
                        self.removed_ids.append(identity)
        finally:
            for parent in changed:
                _sync_directory(parent)
        checked = self._batch_entries
        self.batch = None
        self._batch_entries = 0
        pending = checked == self._batch_limit
        if not pending:
            self.close()
        removed_ids = tuple(self.removed_ids)
        progress = CollectionProgress(checked, self.removed, self.byte_size, pending, removed_ids=removed_ids)
        self.removed = self.byte_size = 0
        self.removed_ids = []
        return progress

    def step(self, conn, *, limit=128):
        """Installed-format compatibility; runtime controllers supply SQL facts separately."""
        if conn.in_transaction:
            raise ValueError('Prepared output collection requires an idle connection')
        try:
            begin_write(conn)
            with self.candidates(limit=limit) as names:
                if names is None:
                    return CollectionProgress(pending=True, blocked=True)
                owned = set()
                if names:
                    names = [str(path) for path in self.batch]
                    for owner, column in self.owners:
                        check_cancellable_work()
                        owned.update(recommendation_output_records.protected(conn, owner, column, names))
                return self.remove_unowned(owned)
        finally:
            conn.rollback()


def collect_orphans(conn):
    collector = OrphanCollector(directory(conn))
    removed = 0
    try:
        while True:
            progress = collector.step(conn)
            removed += progress.files
            if not progress.pending or progress.blocked:
                return removed
    finally:
        collector.close()
