"""Bounded, restartable traversal of flat domain-owned file shards."""
from collections import OrderedDict
from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading
from threading import RLock
import time
import weakref

from . import fao, file_paths
from .activity import check_cancellable_work
from .db_context import release_request_read, sql_only_request_read
from .evidence_ledger import _mkdir, canonical

_CURSORS = OrderedDict()
_MAX_CURSORS = 32
_LOCK = RLock()
_ACTIVE_COLLECTORS = threading.local()
ORPHAN_GRACE_SECONDS = 15 * 60
PENDING_STAGE_GRACE_SECONDS = 3600


def _active_collectors():
    roots = getattr(_ACTIVE_COLLECTORS, 'roots', None)
    if roots is None:
        roots = set()
        _ACTIVE_COLLECTORS.roots = roots
    return roots


@contextmanager
def retained_reader(root):
    """Retain files from before a SQL snapshot until its last file read.

    A shared lease keeps collection from pruning files still referenced by an
    older WAL snapshot. Closing the handle releases it after process exit too.
    """
    root = Path(root)
    # Acquire even for an empty owner: its first publication and collection
    # must not race a reader that already pinned an absent-directory snapshot.
    _mkdir(root)
    resolved = root.resolve()
    if resolved in _active_collectors():
        raise RuntimeError(
            f'Cannot acquire retained_reader for {resolved} while holding collector lock on the same thread')
    with (root / '.readers.lock').open('a+b') as lock:
        while True:
            check_cancellable_work()
            unlock = fao._try_file_lock(lock, exclusive=False)
            if unlock is not None:
                break
            time.sleep(0.025)
        try:
            yield
        finally:
            unlock()


def walk_entries(root, *, pending=False, directories=False, max_depth=None):
    """Stream a tree; skipped entries also consume the caller's work budget."""
    root = Path(root)
    if not root.is_dir():
        return
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.is_symlink():
                yield None
            elif entry.name.startswith('.'):
                yield Path(entry.path) if pending and entry.name.startswith('.fao-pending-') and entry.is_file() else None
            elif entry.is_dir(follow_symlinks=False):
                yield Path(entry.path) if directories else None
                if max_depth is None or max_depth > 0:
                    yield from walk_entries(entry.path, pending=pending, directories=directories,
                                            max_depth=None if max_depth is None else max_depth-1)
            elif entry.is_file(follow_symlinks=False):
                yield Path(entry.path)
            else:
                yield None


@contextmanager
def collector(root):
    """A collector cannot invalidate a file referenced by an older SQL view."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    # Drop any ambient RequestRead held by this thread before trying the
    # exclusive collector lease so our own shared leases neither starve
    # collection nor self-deadlock on subsequent SQL ownership checks.
    release_request_read()
    resolved = root.resolve()
    active = _active_collectors()
    with (root / '.readers.lock').open('a+b') as stream:
        unlock = fao._try_file_lock(stream, exclusive=True)
        if unlock is None:
            yield False
            return
        already = resolved in active
        active.add(resolved)
        try:
            with sql_only_request_read():
                yield True
        finally:
            if not already:
                active.discard(resolved)
            unlock()


class Cursor:
    def __init__(self, root, name, valid_shard, prefixes):
        self.root, self.valid_shard, self.prefixes = root, valid_shard, prefixes
        self.checkpoint = root / name
        try:
            saved = json.loads(fao.read(self.checkpoint).bytes) if self.checkpoint.exists() else {}
        except (FileNotFoundError, fao.CorruptFile, json.JSONDecodeError):
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        self.shard, self.after = saved.get('shard'), saved.get('after_shard', '')
        self.prefix = saved.get('prefix', 0)
        if type(self.prefix) is not int or not 0 <= self.prefix < len(prefixes):
            raise ValueError('Invalid file collection domain cursor')
        if (self.shard is not None and not valid_shard(self.shard)
                or self.after != '' and not valid_shard(self.after)):
            raise ValueError('Invalid file collection shard cursor')
        self.paths = self.folders = None
        self.first = self.following = None
        self.finished = False

    def next(self):
        """Charge files, skipped entries, shard discovery and transitions alike."""
        if self.shard is not None:
            if self.paths is None:
                self.paths = walk_entries(self.root / self.prefixes[self.prefix] / self.shard, max_depth=0)
            try:
                return next(self.paths)
            except StopIteration:
                self.paths.close()
                self.paths = None
                self.after, self.shard = self.shard, None
                return None
        if self.folders is None:
            self.folders = walk_entries(self.root / self.prefixes[self.prefix], directories=True, max_depth=0)
        try:
            path = next(self.folders)
        except StopIteration:
            self.folders.close()
            self.folders = None
            if self.following is None and len(self.prefixes) > 1:
                self.prefix = (self.prefix + 1) % len(self.prefixes)
                self.after = ''
                self.finished = self.prefix == 0
            else:
                # A caller draining a private, stable directory can stop at
                # this boundary. Runtime collectors continue around the ring.
                self.finished = self.following is None
                self.shard = self.following or self.first
            self.first = self.following = None
            return None
        if path is not None and self.valid_shard(path.name) and path.is_dir():
            name = path.name
            if self.first is None or name < self.first:
                self.first = name
            if name > self.after and (self.following is None or name < self.following):
                self.following = name
        return None

    def save(self):
        saved = {'shard': self.shard, 'after_shard': self.after}
        if len(self.prefixes) > 1:
            saved['prefix'] = self.prefix
        fao.write(self.checkpoint, canonical(saved))

    def close(self):
        for stream in (self.paths, self.folders):
            if stream is not None:
                stream.close()
        self.paths = self.folders = None


@contextmanager
def collection(conn, root, *, name, valid_shard, prefixes=('',)):
    # Keep live directory streams per owner so 256-entry slices advance
    # monotonically across shards of any size without livelocking on entry 0.
    # Completed shard progress survives restarts via `.collect.json`.
    prefixes = tuple(prefixes)
    resolved_root = Path(root).resolve()
    has_close_cb = hasattr(conn, '_close_callbacks')
    weakrefable = False
    if has_close_cb:
        key = (conn, resolved_root, name, prefixes)
    elif conn is not None and not isinstance(conn, (Path, str)):
        try:
            weakref.ref(conn)
        except TypeError:
            weakrefable = False
        else:
            weakrefable = True
            key = (id(conn), resolved_root, name, prefixes)
    if not has_close_cb and not weakrefable:
        cursor = Cursor(root, name, valid_shard, prefixes)
        try:
            yield cursor
        finally:
            cursor.close()
        return
    evicted = None
    with _LOCK:
        entry = _CURSORS.pop(key, None)
        if entry is not None:
            _CURSORS[key] = entry
    if entry is None:
        # Read checkpoint metadata outside the module lock so concurrent
        # collectors never wait on filesystem I/O.
        new_cursor = Cursor(root, name, valid_shard, prefixes)
        new_lock = RLock()
        with _LOCK:
            entry = _CURSORS.pop(key, None)
            if entry is None:
                def release():
                    with _LOCK:
                        if _CURSORS.get(key) is entry:
                            del _CURSORS[key]
                    with new_lock:
                        new_cursor.close()
                finalizer = None
                if has_close_cb:
                    conn._close_callbacks.append(release)
                else:
                    finalizer = weakref.finalize(conn, release)
                entry = (new_cursor, new_lock, conn if has_close_cb else None, release, finalizer)
                if len(_CURSORS) >= _MAX_CURSORS:
                    evicted = _CURSORS.popitem(last=False)[1]
            else:
                new_cursor.close()
            _CURSORS[key] = entry
    cursor, cursor_lock = entry[0], entry[1]
    if evicted is not None:
        evicted_cursor, evicted_lock, evicted_conn, evicted_release, evicted_finalizer = evicted
        if evicted_conn is not None:
            try:
                evicted_conn._close_callbacks.remove(evicted_release)
            except (AttributeError, ValueError):
                pass
        if evicted_finalizer is not None:
            evicted_finalizer.detach()
        with evicted_lock:
            evicted_cursor.close()
    with cursor_lock:
        yield cursor


def step_cursor(work, limit, classify, *, state=None):
    """Advance a collection cursor up to `limit` steps, yielding non-None `classify(path)` items."""
    work.finished = False
    for _ in range(limit):
        path = work.next()
        if work.finished:
            return
        if path is None:
            continue
        item = classify(path)
        if item is not None:
            yield item
    if state is not None and not work.finished:
        state['more'] = True


def read_aged_info(path, before, *, max_bytes=fao.MAX_BYTES):
    """Return verified file info when `path` has not been modified since `before`, else None."""
    try:
        if path.stat().st_mtime > before:
            return None
        info = fao.read(path, max_bytes=max_bytes).info
    except (FileNotFoundError, fao.FileChanged, fao.CorruptFile):
        return None
    return info if info.mtime_ns / 1e9 <= before else None


def classify_sharded_record(root, path, *, before, max_bytes, suffix, record_id):
    """Classify a `kind/by-id/<shard>/<id><suffix>` or `kind/<shard>/<sha256><suffix>` file."""
    identity = record_id(path)
    parts = path.relative_to(root).parts
    if identity is not None:
        reference = identity
    elif (len(parts) == 3 and path.suffix == suffix
            and file_paths.is_shard_dir(path.parent.name)
            and file_paths.is_hex_id(path.stem, 64)
            and path.stem[:2] == path.parent.name):
        reference = bytes.fromhex(path.stem)
    else:
        return None
    info = read_aged_info(path, before, max_bytes=max_bytes)
    return (parts[0], reference, path, info) if info is not None else None


@contextmanager
def scan_garbage(owner, root, *, name, valid_shard, prefixes=('',), limit=256, classify,
                 state=None, budget_error='Collection budget must be 1 to 512'):
    """Acquire the exclusive collector lease and yield bounded classified candidates."""
    if type(limit) is not int or not 1 <= limit <= 512:
        raise ValueError(budget_error)
    with collector(root) as admitted:
        if not admitted:
            if state is not None:
                state['blocked'] = True
            yield iter(())
            return
        with collection(owner, root, name=name, valid_shard=valid_shard, prefixes=prefixes) as work:
            try:
                yield step_cursor(work, limit, classify, state=state)
            finally:
                work.save()
