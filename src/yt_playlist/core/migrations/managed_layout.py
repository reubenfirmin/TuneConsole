"""Convert file references first, then retire the old copies after SQL commits."""
import json
from pathlib import Path

from .. import fao, file_paths
from ..schema_contract import MigrationError
from ..sqlite_lifecycle import database_path

NAME = 'managed_layout'
CLEANUP = 'remove_superseded_files'


def superseded(paths, path):
    if paths is not None:
        paths.add(Path(path))


def _manifest(conn):
    return file_paths.directory(conn, 'retired-files')


def _check_path(conn, path):
    database = Path(database_path(conn)).resolve()
    allowed = {database.name + '.' + owner for owner in (
        'collections', 'descriptions', 'embeddings', 'vibe-models', 'vibe-provenance')}
    allowed.add('sample-attributes')
    relative = path.relative_to(database.parent)
    if len(relative.parts) < 2 or relative.parts[0] not in allowed or path.resolve() != path:
        raise MigrationError('Invalid location for retired file')
    return str(relative)


def install(conn, _context):
    from . import (audio_file_layout, collection_file_layout, evidence_file_layout,
                   metadata_file_layout, playback_action_formats, vibe_file_layout)

    paths = set()
    for domain in (playback_action_formats, collection_file_layout, audio_file_layout,
                   metadata_file_layout, evidence_file_layout, vibe_file_layout):
        domain.install(conn, paths)
        domain.validate(conn)
    # A rollback leaves the old references intact. Retrying replaces this list
    # before commit, including when the retry has no files left to retire.
    if paths or _manifest(conn).exists():
        records = [(_check_path(conn, path), fao.read(path).info.identity) for path in sorted(paths)]
        fao.write(_manifest(conn), fao.Content(json.dumps(records).encode(), durable=True))


def cleanup(conn, _context):
    from . import collection_file_layout, evidence_file_layout, metadata_file_layout, vibe_file_layout

    for domain in (collection_file_layout, metadata_file_layout, evidence_file_layout, vibe_file_layout):
        domain.cleanup(conn)
    manifest = _manifest(conn)
    if not manifest.exists():
        return
    root = Path(database_path(conn)).resolve().parent
    for relative, identity in json.loads(fao.read(manifest).bytes):
        path = root / relative
        _check_path(conn, path)
        if path.exists() and not fao.delete(path, expected=tuple(identity)):
            raise MigrationError(f'Cannot retire changed or busy file {relative}')
    if not fao.delete(manifest):
        raise MigrationError('Cannot remove retired file list')


def validate(conn):
    # File contents are checked when converted. Structural validation checks
    # the resulting database on subsequent starts without a filesystem scan.
    pass
