"""Profile pack paths derived from committed SQL receipt IDs."""
from pathlib import Path

from yt_playlist.core.file_paths import parse_sharded_id, sharded_id_path

_KINDS = ('recording', 'source')


def record_path(kind, identity):
    if kind not in _KINDS:
        raise ValueError('Invalid profile file identity')
    return sharded_id_path(identity, prefix=(kind, 'by-id'), suffix='.json',
                           error='Invalid profile file identity')


def record_id(path):
    parts = Path(path).parts
    if len(parts) < 4 or parts[-4] not in _KINDS:
        return None
    return parse_sharded_id(path, prefix=(parts[-4], 'by-id'), suffix='.json')
