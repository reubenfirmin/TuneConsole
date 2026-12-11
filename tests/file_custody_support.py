"""Focused file fixtures and retained reader helpers for storage tests."""
from contextlib import contextmanager, ExitStack
from dataclasses import replace
import json
from pathlib import Path
import tempfile

from yt_playlist.core import fao
from yt_playlist.core.file_collection import retained_reader
from tests.library_image.file_references import reader_roots


@contextmanager
def retained_readers(conn):
    with ExitStack() as readers:
        for root in sorted(set(reader_roots(conn))):
            readers.enter_context(retained_reader(root))
        yield


def verify(conn):
    assert [row[0] for row in conn.execute('PRAGMA integrity_check')] == ['ok']
    assert conn.execute('PRAGMA foreign_key_check').fetchone() is None


def expire_file(path):
    """Age real FAO bytes past the unowned-file grace period."""
    with fao.read(path) as content:
        encoded, age = content.read(), content.info
    delta = 31 * 86400 * 10**9
    fao.write(path, fao.Content(encoded, metadata=replace(
        age, mtime_ns=age.mtime_ns - delta, ctime_ns=age.ctime_ns - delta)))


def collect_collections(conn):
    """Test helper draining collection-recovery orphan files to completion."""
    from yt_playlist.controllers.collection_retention import CollectionCollector
    from yt_playlist.core.collection_recovery import directory
    from yt_playlist.core.connection_lock import ConnectionLock
    from yt_playlist.core.maintenance_context import MaintenanceDatabase
    from yt_playlist.repos.collection_retention import CollectionRetentionRepo
    collector = CollectionCollector(directory(conn))
    repository = CollectionRetentionRepo(MaintenanceDatabase(conn, ConnectionLock(), None, lambda: False))
    try:
        while not collector.files.complete or collector.files.batch is not None:
            collector.step(repository)
            if collector.files.batch is not None:
                break
        return collector.files.removed
    finally:
        collector.close()


class FileInventory:
    """Explicit fixture inventory; no backup protocol in the production FAO."""

    @staticmethod
    def export(root, paths, target):
        root, target = Path(root).resolve(), Path(target).resolve()
        if root == target:
            raise ValueError('Managed backup needs a separate destination')
        entries = []
        for source in sorted(set(map(Path, paths))):
            relative = source.resolve().relative_to(root)
            destination = target / relative
            fao.write(destination, fao.read(source))
            size, digest = fao.read(destination).digest
            entries.append([relative.as_posix(), size, digest])
        manifest = target / 'manifest.json'
        fao.write(manifest, json.dumps({'format': 'fao-backup-1', 'files': entries},
                                      separators=(',', ':')).encode())
        return str(manifest)

    @staticmethod
    def restore(root, manifest, *, expected):
        root, manifest = Path(root).resolve(), Path(manifest)
        document = json.loads(fao.read(manifest).bytes)
        if (not isinstance(document, dict) or set(document) != {'format', 'files'}
                or document['format'] != 'fao-backup-1' or not isinstance(document['files'], list)):
            raise fao.CorruptFile('Unsupported managed backup')
        required = {Path(path).resolve().relative_to(root).as_posix() for path in expected}
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.fao-restore-', dir=root) as workspace:
            admitted = {}
            for name, size, digest in document['files']:
                relative = Path(name)
                if relative.is_absolute() or '..' in relative.parts or name not in required or name in admitted:
                    raise fao.CorruptFile('Managed backup differs from its domain owners')
                staged = Path(workspace) / relative
                fao.write(staged, fao.read(manifest.parent / relative))
                admitted[name] = staged
                if fao.read(staged).digest != (size, digest):
                    raise fao.CorruptFile('Managed backup differs from its content digest')
            if admitted.keys() != required:
                raise fao.CorruptFile('Managed backup lacks required domain files')
            for name, staged in admitted.items():
                fao.write(root / name, fao.read(staged))


def export_owner(conn, module, root):
    source = module.directory(conn)
    return FileInventory.export(source, module.references(conn), root)


def restore_owner(conn, name, module, manifest):
    root = module.directory(conn)
    FileInventory.restore(root, manifest, expected=module.references(conn))
