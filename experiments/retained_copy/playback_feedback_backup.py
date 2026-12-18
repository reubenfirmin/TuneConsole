"""Snapshot playback captures together with the library's replay receipts."""
from contextlib import contextmanager, nullcontext
import hashlib
import json
from pathlib import Path

from yt_playlist.core import fao, playback_inbox_file
from yt_playlist.core.sqlite_lifecycle import database_path, pin_schema_view


def _database(conn):
    path = database_path(conn)
    if not path:
        raise ValueError('Feedback backup requires a file database')
    return Path(path).resolve()


def _files(inbox):
    """Include the last allocated sequence even when replay emptied the inbox."""
    names = inbox.names()
    if not names and not inbox.sequence.exists():
        return {}
    counter = fao.read(inbox.sequence).bytes
    sequence = int(counter)
    files = {'sequence': hashlib.sha256(counter).hexdigest()}
    for name in names:
        path = inbox.records / name
        data = fao.read(path).bytes
        row = json.loads(data)
        playback_inbox_file.validate_capture(row)
        if inbox._record(row) != path or row['sequence'] > sequence:
            raise ValueError('Invalid playback observation sequence')
        files['records/' + name] = hashlib.sha256(data).hexdigest()
    return files


def _copy(source, target, files):
    origin, destination = source.path.parent, target.path.parent
    if origin == destination:
        raise FileExistsError(destination)
    with target.admission():
        if target.sequence.exists() or target.names():
            raise FileExistsError(destination)
        for name, digest in files.items():
            fao.write(destination / name, fao.read(origin / name, digest=digest))


@contextmanager
def pinned(conn, target, *, backup_root=None):
    """Pin the main database after the queue snapshot, then release capture."""
    if conn.in_transaction:
        raise ValueError('Feedback backup requires an unpinned main connection')
    database = _database(conn)
    source = playback_inbox_file.InboxFile(playback_inbox_file.inbox_path(database))
    destination = playback_inbox_file.inbox_path(target) if backup_root is None else Path(
        backup_root).resolve() / 'playback-feedback' / 'inbox.json'
    fence = source.path.with_suffix('.lock')
    lock = playback_inbox_file.fence(fence, read_only=True) if fence.exists() else nullcontext()
    try:
        with lock:
            manifest = None
            if files := _files(source):
                _copy(source, playback_inbox_file.InboxFile(destination), files)
                manifest = {'format': 3, 'directory': str(destination.parent), 'sha256': files}
            pin_schema_view(conn)
        yield manifest
    finally:
        conn.rollback()


def restore(conn, manifest):
    """Restore an independently owned queue into this disposable library."""
    if (not isinstance(manifest, dict) or manifest.get('format') != 3
            or not isinstance(manifest.get('directory'), str)
            or not isinstance(manifest.get('sha256'), dict) or not manifest['sha256']):
        raise ValueError('Invalid playback feedback backup manifest')
    target = playback_inbox_file.InboxFile(playback_inbox_file.inbox_path(_database(conn)))
    snapshot = Path(manifest['directory']).resolve(strict=True)
    source = playback_inbox_file.InboxFile(snapshot / 'inbox.json')
    files = _files(source)
    if files != manifest['sha256']:
        raise ValueError('Playback feedback backup does not match its manifest')
    if snapshot != target.path.parent:
        _copy(source, target, files)
