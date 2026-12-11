"""Locations chosen by file owners, independent of the file encoding."""
from pathlib import Path
import tempfile

from yt_playlist.core.sqlite_lifecycle import database_path


def root_for_database(path, memory_key, domain):
    if path:
        path = Path(path).resolve()
        return path.with_name(path.name + '.' + domain)
    return Path(tempfile.gettempdir()) / ('tuneconsole-' + domain) / str(memory_key)


def directory(conn, domain, *, memory_key=None):
    path = database_path(conn)
    key = memory_key if memory_key is not None else getattr(conn, '_policy_memory_key', id(conn))
    return root_for_database(path, key, domain)


HEX_CHARS = frozenset('0123456789abcdef')


def is_hex_id(value, length=32):
    return isinstance(value, str) and len(value) == length and all(c in HEX_CHARS for c in value)


def is_shard_dir(name):
    return len(name) == 2 and all(c in HEX_CHARS for c in name)


def sharded_id_path(identity, *, root=None, prefix=('by-id',), suffix='.json',
                    hex_length=None, error='Invalid file identity'):
    """Format a canonical 256-bucket sharded path for a positive integer (or optional hex) ID."""
    if type(identity) is int and identity > 0:
        shard = f'{identity % 256:02x}'
    elif hex_length is not None and is_hex_id(identity, hex_length):
        shard = identity[:2]
    else:
        raise ValueError(error)
    base = Path(root) if root is not None else Path()
    return base.joinpath(*prefix, shard, f'{identity}{suffix}')


def parse_sharded_id(path, *, prefix=('by-id',), suffix='.json', hex_length=None):
    """Inverse of `sharded_id_path`: return the validated canonical ID or None."""
    path = Path(path)
    depth = len(prefix) + 2
    if len(path.parts) < depth or path.suffix != suffix:
        return None
    tail = path.parts[-depth:]
    if tuple(tail[:len(prefix)]) != tuple(prefix):
        return None
    stem = path.stem
    if stem.isascii() and stem.isdecimal() and (hex_length is None or len(stem) < hex_length):
        identity = int(stem)
        if identity <= 0:
            return None
    elif hex_length is not None and is_hex_id(stem, hex_length):
        identity = stem
    else:
        return None
    try:
        expected = sharded_id_path(identity, prefix=prefix, suffix=suffix, hex_length=hex_length)
    except ValueError:
        return None
    return identity if tuple(tail) == expected.parts else None
