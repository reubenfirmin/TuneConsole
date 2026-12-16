"""Bounded opaque output files owned directly by recommendation publications."""
from dataclasses import dataclass
from pathlib import Path
import time
from contextlib import contextmanager

from yt_playlist.core import fao, file_collection, file_paths
from yt_playlist.core.recommendation_files import RecommendationFiles
from yt_playlist.repos import recommendation_file_writes, recommendation_output_records
from yt_playlist.repos.recommendation_output_records import (
    OUTPUT_OWNERS, PUBLICATION_TABLES,
    RADIO_SEED_OWNER, RADIO_SEED_SETTING, RADIO_SEED_SURFACE, REPORT_OWNER, SAVED_OUTPUTS,
    protected_saved,
    saved_reference,
)
from yt_playlist.core.sqlite_lifecycle import begin_write
from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.fao import _sync_directory
from yt_playlist.core.recommendation_content import (
    FORMAT, MAX_BYTES, decode as _decode, decode_json, encode, read, record_id, record_path,
)


def root_for_database(path, memory_key):
    return file_paths.root_for_database(path, memory_key, 'recommendations')


def directory(conn):
    return file_paths.directory(conn, 'recommendations')


def publish(conn, owner, surface, key, encoded, *, age=None):
    """Publish a prepared part in the transaction that owns its reference."""
    files = RecommendationFiles(directory(conn))
    integrity = files.describe(encoded)
    identity = recommendation_file_writes.reserve(conn, owner, surface, key, integrity)
    reference = files.publish_reserved(identity, encoded, expected=integrity, age=age)
    recommendation_file_writes.complete(conn, identity, owner, surface, key, reference)
    return reference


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
        self._cursor = None
        self._cursor_finished = False
        self.batch = None
        self._batch_entries = 0
        self.removed = self.byte_size = 0
        self.removed_ids = []
        self._collecting = False
        self._batch_limit = 256

    def _ensure_cursor(self):
        if self._cursor is None:
            from yt_playlist.core import file_paths
            self._cursor = file_collection.Cursor(
                self.root, '.collect.json', file_paths.is_shard_dir, ('by-id', ''),
            )
        return self._cursor

    def close(self):
        if self._cursor is not None:
            self._cursor.close()
            self._cursor = None
        self._cursor_finished = False
        self.batch = None
        self._batch_entries = 0

    @contextmanager
    def candidates(self, *, limit=256):
        if not 1 <= limit <= 512:
            raise ValueError('Invalid prepared output collection batch')
        self._batch_limit = limit
        with file_collection.collector(self.root) as admitted:
            if not admitted:
                yield None
                return
            if self.batch is None:
                cursor = self._ensure_cursor()
                cursor.finished = False
                steps = 0
                paths = []
                for _ in range(limit):
                    path = cursor.next()
                    if cursor.finished:
                        break
                    steps += 1
                    if path is not None and record_id(path) is not None:
                        paths.append(path)
                self._batch_entries = steps
                self.batch = paths
                self._cursor_finished = cursor.finished
            self._collecting = True
            try:
                yield [str(path) for path in self.batch]
            finally:
                self._collecting = False

    def remove_unowned(self, owned, *, now=None):
        if not self._collecting:
            raise RuntimeError('Prepared output collection requires its file protection')
        cutoff = (time.time() if now is None else now) - file_collection.ORPHAN_GRACE_SECONDS
        changed = set()
        try:
            for path in (self.batch or ()):
                check_cancellable_work()
                if str(path) not in owned:
                    try:
                        identity = record_id(path)
                        if path.stat().st_mtime > cutoff:
                            continue
                        info = fao.read(path).info
                        if info.mtime_ns / 1e9 > cutoff:
                            continue
                        length = info.compressed_bytes
                        if not fao.delete(path, expected=info.identity, missing_ok=True):
                            continue
                    except (FileNotFoundError, fao.FileChanged, fao.CorruptFile):
                        continue
                    changed.add(path.parent)
                    self.removed += 1
                    self.byte_size += length
                    self.removed_ids.append(identity)
        finally:
            for parent in changed:
                _sync_directory(parent)
        if self._cursor is not None:
            self._cursor.save()
        checked = self._batch_entries
        pending = not self._cursor_finished
        self.batch = None
        self._batch_entries = 0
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
