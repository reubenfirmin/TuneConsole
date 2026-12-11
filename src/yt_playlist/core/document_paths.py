"""Canonical numeric-ID JSON paths, with no file or database access."""
from yt_playlist.core.file_paths import parse_sharded_id, sharded_id_path


def record_path(root, identity):
    return sharded_id_path(identity, root=root, error='Invalid document ID')


def record_id(path):
    return parse_sharded_id(path)
