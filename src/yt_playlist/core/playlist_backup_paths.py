"""Pure file names for SQL-owned playlist captures."""
from pathlib import Path

from yt_playlist.core.file_paths import is_hex_id


def record_path(root, identity):
    if not is_hex_id(identity, 32):
        raise ValueError('Playlist backup identity must be a SQL capture ID')
    return Path(root) / (identity + '.json')


def record_id(filename):
    path = Path(filename)
    return path.stem if path.suffix == '.json' and is_hex_id(path.stem, 32) else None
