"""Paths for SQL-owned paid-description result files."""
from yt_playlist.core.file_paths import parse_sharded_id, sharded_id_path


def record_path(root, identity):
    return sharded_id_path(identity, root=root, error='Invalid paid-description file identity')


def record_id(path):
    return parse_sharded_id(path)
