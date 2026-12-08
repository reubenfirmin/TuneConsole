"""Paths for retained playlist backups."""
from yt_playlist.core.file_paths import parse_sharded_id, sharded_id_path


def record_path(root, identity):
    return sharded_id_path(identity, root=root, prefix=('backups',), hex_length=32,
                           error='Invalid action backup file ID')


def record_id(path):
    return parse_sharded_id(path, prefix=('backups',), hex_length=32)
