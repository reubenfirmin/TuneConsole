"""Database-free, bounded directory work for idle file collection."""
import json
import os
from pathlib import Path

from . import fao, file_collection, metadata_file_contract, metadata_runtime_files
from .activity import check_cancellable_work


def prune_retired_tree(root, *, budget=512):
    """Remove a retired ownerless directory tree in bounded chunks without following symlinks.

    Returns (removed_entries, complete). Never opens domain files or touches SQLite.
    """
    root = Path(root)
    if root.is_symlink() or root.is_file():
        root.unlink(missing_ok=True)
        return 1, True
    if not root.is_dir():
        return 0, True

    readers_lock = root / '.readers.lock'
    has_lock = readers_lock.exists()

    def _sweep():
        removed = 0
        stack = [root]
        visited_dirs = []
        while stack and removed < budget:
            check_cancellable_work()
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        if removed >= budget:
                            return removed, False
                        if current == root and entry.name == '.readers.lock':
                            continue
                        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                            try:
                                os.unlink(entry.path)
                                removed += 1
                            except FileNotFoundError:
                                pass
                        else:
                            stack.append(Path(entry.path))
                            visited_dirs.append(Path(entry.path))
            except FileNotFoundError:
                continue
        if stack:
            return removed, False
        for subdir in reversed(visited_dirs):
            try:
                subdir.rmdir()
            except OSError:
                pass
        return removed, True

    if has_lock:
        with file_collection.collector(root) as admitted:
            if not admitted:
                return 0, False
            removed, complete = _sweep()
            if not complete:
                return removed, False
        try:
            readers_lock.unlink(missing_ok=True)
        except OSError:
            pass
    else:
        removed, complete = _sweep()
        if not complete:
            return removed, False

    try:
        root.rmdir()
        return removed, True
    except OSError:
        # Another pass will clean any remaining nested empty directories.
        try:
            has_entries = any(os.scandir(root))
        except FileNotFoundError:
            return removed, True
        return removed, not has_entries


def metadata_owner(root, path):
    """Inspect one legacy envelope; unknown evidence must remain retained."""
    identity = metadata_file_contract.record_id(path)
    if identity is not None:
        return ('receipt', identity)
    try:
        encoded = fao.read(path, max_bytes=metadata_runtime_files.MAX_BYTES).bytes
        body = json.loads(encoded)['body']
        kind, owner, revision = body['kind'], body['owner'], body['revision']
        if not isinstance(owner, list) or len(owner) != (2 if kind == 'alternatives' else 1):
            return None
        if Path(path).resolve() != (root / metadata_runtime_files.relative(kind, owner, revision)).resolve():
            return None
        metadata_runtime_files._verified_data(encoded, kind, owner, revision)
        return kind, owner, revision
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return None


class Orphans:
    def __init__(self, contracts):
        self.contracts = list(contracts)
        self.position = 0
        self.paths = None

    def candidates(self, now, limit=256):
        root, domain = self.contracts[self.position]
        if self.paths is None:
            self.paths = file_collection.walk_entries(root)
        cutoff = now - file_collection.ORPHAN_GRACE_SECONDS
        for _ in range(limit):
            try:
                path = next(self.paths)
            except StopIteration:
                self.close()
                self.position = (self.position + 1) % len(self.contracts)
                break
            if path is None:
                continue
            try:
                if path.stat().st_mtime > cutoff:
                    continue
                info = fao.read(path).info
                if info.mtime_ns / 1e9 <= cutoff:
                    yield root, domain, path, info
            except (FileNotFoundError, fao.FileChanged):
                continue

    def owner(self, root, domain, path):
        return metadata_owner(root, path) if domain == 'metadata-runtime' else None

    def collecting(self, root):
        return file_collection.collector(root)

    def remove(self, path, info):
        try:
            return fao.delete(path, expected=info.identity, missing_ok=True)
        except (FileNotFoundError, fao.FileChanged):
            return 0

    def close(self):
        if self.paths is not None:
            self.paths.close()
            self.paths = None


class Pending:
    """Crash-left unpublished bytes; FAO leases protect active stages."""
    def __init__(self, roots):
        self.paths = self._paths(roots)
        self.complete = False

    def _paths(self, roots):
        for root in set(roots):
            yield from file_collection.walk_entries(root, pending=True)

    def step(self, now, limit=256):
        removed = 0
        cutoff = now - file_collection.PENDING_STAGE_GRACE_SECONDS
        for _ in range(limit):
            try:
                path = next(self.paths)
            except StopIteration:
                self.complete = True
                break
            if path is None or not path.name.startswith('.fao-pending-'):
                continue
            try:
                if path.stat().st_mtime <= cutoff:
                    removed += fao.delete(path, missing_ok=True)
            except FileNotFoundError:
                pass
        return removed

    def close(self):
        self.paths.close()
