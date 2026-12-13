"""Immutable files for retained provider evidence."""
import hashlib
import json
import os

from .evidence_ledger import canonical
from yt_playlist.core import fao, file_paths

FORMAT = 'album-description-1'
MAX_BYTES = 256 * 1024


def directory(conn, memory_key=None):
    key = memory_key or getattr(conn, '_policy_memory_key', f'{os.getpid()}-{id(conn)}')
    return file_paths.directory(conn, 'descriptions', memory_key=key)


def root_for_database(path, memory_key):
    return file_paths.root_for_database(path, memory_key, 'descriptions')


def document(raw):
    """Retain original JSON text as evidence, including its exact formatting."""
    if not isinstance(raw, str) or not isinstance(json.loads(raw), dict):
        raise ValueError('Album description result must be a JSON object')
    # Validate finite JSON values before any filesystem publication.
    canonical(json.loads(raw))
    encoded = canonical({'format': FORMAT, 'record_json': raw})
    if len(encoded) > MAX_BYTES:
        raise ValueError('Album description result exceeds its file byte budget')
    return encoded


def _existing(path, *, with_age=False, digest=None):
    with fao.read(path, max_bytes=MAX_BYTES, digest=digest) as stream:
        encoded = stream.read(MAX_BYTES + 1)
        age = stream.info
    return (encoded, age) if with_age else encoded


def publish_reserved(root, identity, raw, *, age=None):
    encoded = document(raw)
    path = file_paths.sharded_id_path(identity, root=root, error='Invalid paid-description file identity')
    with fao.prepare(path, fao.Content(encoded, metadata=age, max_bytes=MAX_BYTES)) as prepared:
        prepared.publish()
    return str(path), hashlib.sha256(encoded).hexdigest(), len(encoded)


def read(filename, digest, *, with_age=False):
    if file_paths.parse_sharded_id(filename) is None:
        raise ValueError('Invalid paid-description file identity')
    try:
        encoded, age = _existing(filename, with_age=True, digest=digest)
    except (fao.CorruptFile, fao.FileBudgetExceeded) as exc:
        raise ValueError('Album description file does not match its digest') from exc
    if len(encoded) > MAX_BYTES:
        raise ValueError('Album description file does not match its digest')
    value = json.loads(encoded)
    if (not isinstance(value, dict) or set(value) != {'format', 'record_json'}
            or value['format'] != FORMAT or document(value['record_json']) != encoded):
        raise ValueError('Unsupported album description file')
    return (value['record_json'], age) if with_age else value['record_json']
