"""Coordinate SQL ownership with database-free file inspection and deletion."""
import json
from pathlib import Path
import time

from yt_playlist.core import fao, file_collection
from yt_playlist.core.activity import WorkBudgetExceeded, check_cancellable_work
from yt_playlist.repos.managed_file_candidates import Orphans, Pending, prune_retired_tree
from yt_playlist.core.worker_coordinator import finalizer


def _pending_receipt_path(roots, kind, owner_id, file_address):
    shard = f'{file_address % 256:02x}'
    name = f'{file_address}.json'
    if kind == 'recommendation-output':
        root = roots.get('recommendations')
        return root / 'by-id' / shard / name if root else None
    if kind == 'runtime-metadata':
        root = roots.get('metadata-runtime')
        return root / 'by-id' / shard / name if root else None
    if kind == 'profile':
        root = roots.get('profiles')
        return root / owner_id / 'by-id' / shard / name if root and owner_id in ('recording', 'source') else None
    if kind == 'prediction-provenance':
        root = roots.get('vibe-provenance')
        return root / 'by-id' / shard / name if root else None
    if kind == 'listening-evidence':
        root = roots.get('evidence')
        if not root:
            return None
        try:
            sub = json.loads(owner_id)[0]
        except (ValueError, TypeError, IndexError):
            return None
        return root / sub / shard / name
    if kind == 'vibe-model':
        root = roots.get('vibe-models')
        if not root:
            return None
        try:
            identity = int(owner_id)
        except (ValueError, TypeError):
            return None
        return root / 'by-id' / f'{identity % 256:02x}' / f'{identity}.json'
    root = roots.get('collections')
    return root / 'by-id' / shard / name if root else None


class ManagedFileRetention:
    def __init__(self, database, repository, contracts, pending_roots, *,
                 retired_roots=(), retired_files=(), retired_globs=()):
        self.database, self.repository = database, repository
        self.contracts, self.pending_roots = contracts, pending_roots
        self.retired_roots = tuple(retired_roots)
        self.retired_files = tuple(retired_files)
        self.retired_globs = tuple(retired_globs)
        self.pending = False
        self._pending_watermark = None
        self._detached_rec_cursor = 0

    def _domain_roots(self):
        roots = {}
        for root in self.pending_roots:
            path = Path(root)
            name = path.name
            for suffix in ('recommendations', 'metadata-runtime', 'profiles', 'vibe-provenance',
                           'vibe-models', 'evidence', 'collections'):
                if name.endswith('.' + suffix):
                    roots[suffix] = path
                    break
        return roots

    def maintain(self, now, *, max_seconds=1.0):
        work = getattr(self.database, '_managed_file_orphans', None)
        if work is None:
            work = self.database._managed_file_orphans = Orphans(self.contracts)
        removed = 0
        self.pending = False
        if isinstance(work, Orphans) and self.contracts:
            deadline = time.monotonic() + max_seconds
            completed = 0
            total = len(self.contracts)
            while completed < total:
                position = work.position
                for root, domain, path, info in work.candidates(now):
                    owner = work.owner(root, domain, path)
                    removed += self._collect(work, root, domain, path, info, owner)
                if work.position != position:
                    completed += 1
                if time.monotonic() >= deadline:
                    self.pending = True
                    break
                try:
                    check_cancellable_work()
                except WorkBudgetExceeded:
                    self.pending = True
                    break
        else:
            for root, domain, path, info in work.candidates(now):
                owner = work.owner(root, domain, path)
                removed += self._collect(work, root, domain, path, info, owner)
        if self.pending_roots:
            pending = getattr(self.database, '_managed_file_pending', None)
            if pending is None:
                pending = self.database._managed_file_pending = Pending(self.pending_roots)
            deadline = time.monotonic() + max_seconds
            while not pending.complete:
                removed += pending.step(now)
                if pending.complete:
                    pending.close()
                    del self.database._managed_file_pending
                    break
                if time.monotonic() >= deadline:
                    self.pending = True
                    break
                try:
                    check_cancellable_work()
                except WorkBudgetExceeded:
                    self.pending = True
                    break
            removed += self._prune_dead_receipts(now)
        if self.retired_roots or self.retired_files or self.retired_globs:
            removed += self._prune_retired(max_seconds=max_seconds)
        return removed

    def _prune_retired(self, *, max_seconds=1.0):
        removed = 0
        for path in self.retired_files:
            try:
                Path(path).unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except OSError:
                pass
        roots = list(self.retired_roots)
        for parent, pattern in self.retired_globs:
            parent_path = Path(parent)
            if parent_path.is_dir():
                roots.extend(sorted(parent_path.glob(pattern)))
        deadline = time.monotonic() + max_seconds
        for root in roots:
            while True:
                try:
                    count, complete = prune_retired_tree(root, budget=512)
                except WorkBudgetExceeded:
                    self.pending = True
                    return removed
                removed += count
                if complete:
                    break
                if count == 0:
                    # Blocked by an active reader fence; wait for next idle cycle.
                    break
                if time.monotonic() >= deadline:
                    self.pending = True
                    return removed
                try:
                    check_cancellable_work()
                except WorkBudgetExceeded:
                    self.pending = True
                    return removed
        return removed

    def _prune_dead_receipts(self, now):
        roots = self._domain_roots()
        removed = 0
        evidence_root = roots.get('evidence')
        if evidence_root is not None and hasattr(self.repository, 'unselected_evidence_receipts'):
            rows = self.repository.unselected_evidence_receipts(limit=256)
            if rows:
                cutoff = now - file_collection.ORPHAN_GRACE_SECONDS
                removable = []
                with file_collection.collector(evidence_root) as admitted:
                    if admitted:
                        for file_address, sub in rows:
                            path = evidence_root / sub / f'{file_address % 256:02x}' / f'{file_address}.json'
                            try:
                                st = path.stat()
                            except FileNotFoundError:
                                removable.append(file_address)
                                continue
                            if st.st_mtime > cutoff:
                                continue
                            try:
                                info = fao.read(path).info
                            except FileNotFoundError:
                                removable.append(file_address)
                                continue
                            except fao.CorruptFile:
                                continue
                            if info.mtime_ns / 1e9 > cutoff:
                                continue
                            try:
                                if fao.delete(path, expected=info.identity, missing_ok=True):
                                    removed += 1
                                    removable.append(file_address)
                                elif not path.exists():
                                    removable.append(file_address)
                            except fao.FileChanged:
                                continue
                if removable:
                    self.repository.delete_evidence_receipts(removable)
                    if len(rows) == 256:
                        self.pending = True
        rec_root = roots.get('recommendations')
        if rec_root is not None and hasattr(self.repository, 'detached_recommendation_receipts'):
            rows = self.repository.detached_recommendation_receipts(self._detached_rec_cursor, limit=256)
            if not rows:
                self._detached_rec_cursor = 0
            else:
                cutoff = now - file_collection.ORPHAN_GRACE_SECONDS
                paths = {
                    row_id: rec_root / 'by-id' / f'{file_address % 256:02x}' / f'{file_address}.json'
                    for row_id, file_address in rows
                }
                removable = []
                with file_collection.collector(rec_root) as admitted:
                    if admitted:
                        protected = self.repository.protected_recommendation_files([str(p) for p in paths.values()])
                        for row_id, _file_address in rows:
                            path = paths[row_id]
                            if str(path) in protected:
                                continue
                            try:
                                st = path.stat()
                            except FileNotFoundError:
                                removable.append(row_id)
                                continue
                            if st.st_mtime > cutoff:
                                continue
                            try:
                                info = fao.read(path).info
                            except FileNotFoundError:
                                removable.append(row_id)
                                continue
                            except fao.CorruptFile:
                                continue
                            if info.mtime_ns / 1e9 > cutoff:
                                continue
                            try:
                                if fao.delete(path, expected=info.identity, missing_ok=True):
                                    removed += 1
                                    removable.append(row_id)
                                elif not path.exists():
                                    removable.append(row_id)
                            except fao.FileChanged:
                                continue
                if removable:
                    self.repository.delete_detached_recommendation_receipts(removable)
                if len(rows) == 256:
                    self._detached_rec_cursor = rows[-1][1]
                    self.pending = True
                else:
                    self._detached_rec_cursor = 0
        if hasattr(self.repository, 'max_pending_receipt_id'):
            if self._pending_watermark is None:
                max_id = self.repository.max_pending_receipt_id()
                if max_id is not None:
                    self._pending_watermark = (max_id, now)
            else:
                watermark_id, observed_at = self._pending_watermark
                if now - observed_at >= file_collection.PENDING_STAGE_GRACE_SECONDS:
                    rows = self.repository.pending_receipts_up_to(watermark_id, limit=256)
                    if not rows:
                        max_id = self.repository.max_pending_receipt_id()
                        self._pending_watermark = (max_id, now) if max_id is not None else None
                    else:
                        cutoff = now - file_collection.PENDING_STAGE_GRACE_SECONDS
                        removable = []
                        for row_id, kind, owner_id, file_address in rows:
                            path = _pending_receipt_path(roots, kind, owner_id, file_address)
                            if path is None or not path.exists():
                                removable.append(row_id)
                                continue
                            try:
                                st = path.stat()
                            except FileNotFoundError:
                                removable.append(row_id)
                                continue
                            if st.st_mtime <= cutoff:
                                try:
                                    info = fao.read(path).info
                                    if info.mtime_ns / 1e9 <= cutoff:
                                        if fao.delete(path, expected=info.identity, missing_ok=True):
                                            removed += 1
                                            removable.append(row_id)
                                        elif not path.exists():
                                            removable.append(row_id)
                                except (FileNotFoundError, fao.FileChanged, fao.CorruptFile):
                                    if not path.exists():
                                        removable.append(row_id)
                        if removable:
                            self.repository.delete_pending_receipts(removable)
                        if len(rows) == 256 and removable:
                            self.pending = True
                        elif not removable:
                            max_id = self.repository.max_pending_receipt_id()
                            self._pending_watermark = (max_id, now) if max_id is not None else None
        return removed

    @finalizer
    def _collect(self, work, root, domain, path, info, owner=None):
        # Only this candidate's ownership check and deletion exclude publishers;
        # filesystem enumeration and bz2 envelope decoding never reserve the writer.
        deleted = 0
        with self.repository.reservation(domain), work.collecting(root) as admitted:
            if admitted:
                if not self.repository.required(domain, path, owner):
                    deleted = work.remove(path, info)
        if deleted and domain == 'metadata-runtime' and isinstance(owner, tuple) and owner[0] == 'receipt':
            self.repository.delete_metadata_receipt(owner[1])
        return deleted

    def close(self):
        for name in ('_managed_file_orphans', '_managed_file_pending'):
            work = getattr(self.database, name, None)
            if work is not None:
                work.close()
                delattr(self.database, name)
