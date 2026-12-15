"""Coordinate SQL ownership with database-free file inspection and deletion."""
import json
import os
from pathlib import Path
import time

from yt_playlist.core import fao, file_collection, file_pack, file_paths
from yt_playlist.core.activity import WorkBudgetExceeded, check_cancellable_work
from yt_playlist.repos.managed_file_candidates import Orphans, Pending, prune_retired_tree
from yt_playlist.core.worker_coordinator import finalize, finalizer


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
                 retired_roots=(), retired_files=(), retired_globs=(), legacy_shard_roots=()):
        self.database, self.repository = database, repository
        self.contracts, self.pending_roots = contracts, pending_roots
        self.retired_roots = tuple(retired_roots)
        self.retired_files = tuple(retired_files)
        self.retired_globs = tuple(retired_globs)
        self.legacy_shard_roots = tuple(legacy_shard_roots)
        self.pending = False
        self._pending_watermark = None
        self._detached_rec_cursor = 0
        self._next_pending_scan_at = 0.0
        self._legacy_shards_done = set()
        self.contention_deferred = False

    def _budget_exhausted(self, deadline, *, contention_if_zero=None):
        if time.monotonic() >= deadline:
            self.pending = True
            if contention_if_zero == 0:
                self.contention_deferred = True
            return True
        try:
            check_cancellable_work()
        except WorkBudgetExceeded:
            self.pending = True
            if contention_if_zero == 0:
                self.contention_deferred = True
            return True
        return False

    def _remove_aged_receipt(self, path, cutoff):
        if path is None:
            return False, True
        try:
            st = path.stat()
        except FileNotFoundError:
            return False, True
        if st.st_mtime > cutoff:
            return False, False
        try:
            info = fao.read(path).info
            if info.mtime_ns / 1e9 > cutoff:
                return False, False
            if fao.delete(path, expected=info.identity, missing_ok=True):
                return True, True
            return False, not path.exists()
        except (FileNotFoundError, fao.FileChanged, fao.CorruptFile):
            return False, not path.exists()

    def _unrequired_batch(self, batch):
        if not batch:
            return []
        if callable(getattr(type(self.repository), 'filter_unrequired', None)):
            return self.repository.filter_unrequired(batch)
        return batch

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
        self.contention_deferred = False
        if isinstance(work, Orphans) and self.contracts:
            deadline = time.monotonic() + max_seconds
            completed = 0
            total = len(self.contracts)
            while completed < total:
                position = work.position
                batch = [(root, domain, path, info, work.owner(root, domain, path))
                         for root, domain, path, info in work.candidates(now)]
                unrequired = self._unrequired_batch(batch)
                if unrequired:
                    removed += self._collect_batch(work, unrequired)
                if work.position != position:
                    completed += 1
                if self._budget_exhausted(deadline, contention_if_zero=removed):
                    break
        else:
            batch = [(root, domain, path, info, work.owner(root, domain, path))
                     for root, domain, path, info in work.candidates(now)]
            unrequired = self._unrequired_batch(batch)
            if unrequired:
                removed += self._collect_batch(work, unrequired)
        if self.pending_roots:
            pending = getattr(self.database, '_managed_file_pending', None)
            if pending is None and now >= self._next_pending_scan_at:
                pending = self.database._managed_file_pending = Pending(self.pending_roots)
            if pending is not None:
                deadline = time.monotonic() + max_seconds
                while not pending.complete:
                    removed += pending.step(now)
                    if pending.complete:
                        pending.close()
                        del self.database._managed_file_pending
                        self._next_pending_scan_at = now + file_collection.ORPHAN_GRACE_SECONDS
                        break
                    if self._budget_exhausted(deadline):
                        break
            removed += self._prune_dead_receipts(now, max_seconds=max_seconds)
        if self.retired_roots or self.retired_files or self.retired_globs:
            removed += self._prune_retired(max_seconds=max_seconds)
        if self.legacy_shard_roots:
            removed += self._prune_empty_legacy_shards(max_seconds=max_seconds)
        self.pack_small_files(max_seconds=min(0.5, max_seconds))
        return removed

    def pack_small_files(
        self,
        *,
        domains=('metadata-runtime', 'catalog-redirects', 'playback-documents'),
        limit=128,
        min_files=16,
        max_seconds=0.5,
    ):
        """Combine loose small immutable JSON records into bounded pack files."""
        if not self.contracts or not hasattr(self.repository, 'pack_candidates'):
            return 0
        roots = {domain: Path(root) for root, domain in self.contracts}
        packed_total = 0
        deadline = time.monotonic() + max_seconds
        for domain in domains:
            root = roots.get(domain)
            if root is None or not root.is_dir():
                continue
            sql_kind = 'runtime-metadata' if domain == 'metadata-runtime' else domain
            candidates = self.repository.pack_candidates(sql_kind, limit=limit)
            if len(candidates) < min_files:
                continue
            items = []
            for row_id, file_address, digest, byte_size in candidates:
                if self._budget_exhausted(deadline):
                    return packed_total
                path = file_paths.sharded_id_path(file_address, root=root)
                try:
                    raw = fao.read(path, max_bytes=byte_size, digest=digest).bytes
                except (FileNotFoundError, fao.CorruptFile, fao.FileBudgetExceeded):
                    continue
                if len(raw) != byte_size:
                    continue
                items.append((row_id, digest, raw))
            if len(items) < min_files:
                continue
            item_index = 0
            for pack in file_pack.encode(
                (item[2] for item in items),
                header=b'',
                target_bytes=file_pack.MAX_BYTES,
                max_bytes=file_pack.MAX_BYTES,
                max_rows=limit,
            ):
                count = len(pack.records)
                batch_items = items[item_index:item_index + count]
                item_index += count
                if count < min_files:
                    continue
                pack_file_id = finalize(self.repository.next_pack_file_id)
                pack_path = file_paths.sharded_id_path(pack_file_id, root=root)
                with file_collection.retained_reader(root):
                    with fao.prepare(pack_path, fao.Content(pack.raw, max_bytes=file_pack.MAX_BYTES)) as prepared:
                        prepared.publish()
                    placements = [
                        (row_id, digest, rec.offset, rec.size)
                        for (row_id, digest, _raw), rec in zip(batch_items, pack.records, strict=True)
                    ]
                    packed_total += finalize(self.repository.commit_packed_files, sql_kind, pack_file_id, placements)
        return packed_total

    def _prune_empty_legacy_shards(self, *, max_seconds=1.0):
        removed = 0
        deadline = time.monotonic() + max_seconds
        for root in self.legacy_shard_roots:
            if root in self._legacy_shards_done:
                continue
            root_path = Path(root)
            if not root_path.is_dir():
                self._legacy_shards_done.add(root)
                continue
            with file_collection.collector(root_path) as admitted:
                if not admitted:
                    self.pending = True
                    continue
                try:
                    with os.scandir(root_path) as entries:
                        for entry in entries:
                            if self._budget_exhausted(deadline):
                                return removed
                            if (entry.is_symlink()
                                    or not entry.is_dir(follow_symlinks=False)
                                    or not file_paths.is_shard_dir(entry.name)):
                                continue
                            try:
                                os.rmdir(entry.path)
                                removed += 1
                            except OSError:
                                pass
                except FileNotFoundError:
                    pass
                self._legacy_shards_done.add(root)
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
                if self._budget_exhausted(deadline):
                    return removed
        return removed

    def _prune_dead_receipts(self, now, *, max_seconds=1.0):
        roots = self._domain_roots()
        removed = 0
        slice_budget = max(0.25, max_seconds * 0.5)
        evidence_root = roots.get('evidence')
        if evidence_root is not None and hasattr(self.repository, 'unselected_evidence_receipts'):
            deadline = time.monotonic() + slice_budget
            cutoff = now - file_collection.ORPHAN_GRACE_SECONDS
            while True:
                rows = self.repository.unselected_evidence_receipts(limit=256)
                if not rows:
                    break
                removable = []
                blocked = False
                with file_collection.collector(evidence_root) as admitted:
                    if not admitted:
                        blocked = True
                    else:
                        for file_address, sub in rows:
                            path = evidence_root / sub / f'{file_address % 256:02x}' / f'{file_address}.json'
                            deleted, drop = self._remove_aged_receipt(path, cutoff)
                            if deleted:
                                removed += 1
                            if drop:
                                removable.append(file_address)
                if blocked:
                    self.pending = True
                    self.contention_deferred = True
                    break
                if removable:
                    finalize(self.repository.delete_evidence_receipts, removable)
                if len(rows) < 256 or not removable:
                    break
                if self._budget_exhausted(deadline):
                    break
        rec_root = roots.get('recommendations')
        if rec_root is not None and hasattr(self.repository, 'detached_recommendation_receipts'):
            deadline = time.monotonic() + slice_budget
            cutoff = now - file_collection.ORPHAN_GRACE_SECONDS
            while True:
                rows = self.repository.detached_recommendation_receipts(self._detached_rec_cursor, limit=256)
                if not rows:
                    self._detached_rec_cursor = 0
                    break
                paths = {
                    row_id: rec_root / 'by-id' / f'{file_address % 256:02x}' / f'{file_address}.json'
                    for row_id, file_address in rows
                }
                removable = []
                blocked = False
                with file_collection.collector(rec_root) as admitted:
                    if not admitted:
                        blocked = True
                    else:
                        protected = self.repository.protected_recommendation_files([str(p) for p in paths.values()])
                        for row_id, _file_address in rows:
                            path = paths[row_id]
                            if str(path) in protected:
                                continue
                            deleted, drop = self._remove_aged_receipt(path, cutoff)
                            if deleted:
                                removed += 1
                            if drop:
                                removable.append(row_id)
                if blocked:
                    # Do NOT advance _detached_rec_cursor when blocked by a reader lease.
                    self.pending = True
                    self.contention_deferred = True
                    break
                if removable:
                    finalize(self.repository.delete_detached_recommendation_receipts, removable)
                if len(rows) < 256:
                    self._detached_rec_cursor = 0
                    break
                self._detached_rec_cursor = rows[-1][1]
                if self._budget_exhausted(deadline):
                    break
        if hasattr(self.repository, 'max_pending_receipt_id'):
            if self._pending_watermark is None:
                max_id = self.repository.max_pending_receipt_id()
                if max_id is not None:
                    self._pending_watermark = (max_id, now)
            else:
                watermark_id, observed_at = self._pending_watermark
                if now - observed_at >= file_collection.PENDING_STAGE_GRACE_SECONDS:
                    deadline = time.monotonic() + slice_budget
                    cutoff = now - file_collection.PENDING_STAGE_GRACE_SECONDS
                    while True:
                        rows = self.repository.pending_receipts_up_to(watermark_id, limit=256)
                        if not rows:
                            max_id = self.repository.max_pending_receipt_id()
                            self._pending_watermark = (max_id, now) if max_id is not None else None
                            break
                        removable = []
                        for row_id, kind, owner_id, file_address in rows:
                            path = _pending_receipt_path(roots, kind, owner_id, file_address)
                            deleted, drop = self._remove_aged_receipt(path, cutoff)
                            if deleted:
                                removed += 1
                            if drop:
                                removable.append(row_id)
                        if removable:
                            finalize(self.repository.delete_pending_receipts, removable)
                        if not removable or len(rows) < 256:
                            max_id = self.repository.max_pending_receipt_id()
                            self._pending_watermark = (max_id, now) if max_id is not None else None
                            break
                        if self._budget_exhausted(deadline):
                            break
        return removed

    @finalizer
    def _collect_batch(self, work, batch):
        # Group by (root, domain) so one slice takes one writer reservation and
        # collector lease per domain instead of one finalizer per file.
        deleted = 0
        receipt_ids = []
        grouped = {}
        for root, domain, path, info, owner in batch:
            grouped.setdefault((root, domain), []).append((path, info, owner))
        for (root, domain), entries in grouped.items():
            with self.repository.reservation(domain), work.collecting(root) as admitted:
                if not admitted:
                    self.contention_deferred = True
                    continue
                retained = None
                if (domain == 'metadata-runtime'
                        and callable(getattr(type(self.repository), 'retained_metadata', None))):
                    owners = [owner for _path, _info, owner in entries if owner is not None]
                    retained = self.repository.retained_metadata(owners) if owners else set()
                for path, info, owner in entries:
                    required = (owner is None or owner in retained) if retained is not None else self.repository.required(domain, path, owner)
                    if not required:
                        if work.remove(path, info):
                            deleted += 1
                            if domain == 'metadata-runtime' and owner is not None:
                                receipt_ids.append(owner)
        if receipt_ids:
            self.repository.delete_metadata_receipts(receipt_ids)
        return deleted

    @finalizer
    def _collect(self, work, root, domain, path, info, owner=None):
        return self._collect_batch(work, [(root, domain, path, info, owner)])

    def close(self):
        for name in ('_managed_file_orphans', '_managed_file_pending'):
            work = getattr(self.database, name, None)
            if work is not None:
                work.close()
                delattr(self.database, name)
