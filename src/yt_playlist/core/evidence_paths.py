"""Detached identities for immutable listening evidence files."""
from pathlib import Path

from yt_playlist.core.file_paths import parse_sharded_id, sharded_id_path

KINDS = frozenset(('opportunity', 'response', 'forecast', 'artifact', 'report', 'checkpoint'))
MAX_BYTES = 8 * 1024 * 1024


def record_key(kind, identity):
    if kind not in KINDS or not str(identity):
        raise ValueError('Invalid listening evidence identity')
    return kind, str(identity)


def record_path(root, kind, identity):
    if kind not in KINDS:
        raise ValueError('Invalid listening evidence file identity')
    return sharded_id_path(identity, root=root, prefix=(kind,),
                           error='Invalid listening evidence file identity')


def record_id(path):
    parts = Path(path).parts
    if len(parts) < 3 or parts[-3] not in KINDS:
        return None
    return parse_sharded_id(path, prefix=(parts[-3],))


def maintenance_path(root, identity, name):
    if type(identity) is not int or identity != 1 or name not in ('inventory', 'retirements'):
        raise ValueError('Invalid listening evidence maintenance owner')
    return Path(root) / 'maintenance' / str(identity) / (name + '.json')
