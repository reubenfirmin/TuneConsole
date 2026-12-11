"""Paths for immutable embedding packs owned by SQL file receipt IDs."""
from pathlib import Path

from yt_playlist.core.file_paths import parse_sharded_id, sharded_id_path

_KINDS = ('recording', 'artist')


def record_path(kind, identity):
    if kind not in _KINDS:
        raise ValueError('Invalid embedding file identity')
    return sharded_id_path(identity, prefix=(kind, 'by-id'), suffix='.bin',
                           error='Invalid embedding file identity')


def record_id(path):
    parts = Path(path).parts
    if len(parts) < 4 or parts[-4] not in _KINDS:
        return None
    return parse_sharded_id(path, prefix=(parts[-4], 'by-id'), suffix='.bin')
