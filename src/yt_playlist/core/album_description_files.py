"""Immutable files for retained provider evidence and installed paid-result migration."""
import hashlib
import json
import os
from pathlib import Path
import tempfile

from .evidence_ledger import canonical
from .description_paths import record_id, record_path
from yt_playlist.core import fao
from yt_playlist.repos.connection import database_filename

FORMAT = 'album-description-1'
MAX_BYTES = 256 * 1024


def directory(conn, memory_key=None):
    path = database_filename(conn)
    memory_key = memory_key or getattr(conn, '_policy_memory_key', f'{os.getpid()}-{id(conn)}')
    return root_for_database(path, memory_key)


def root_for_database(path, memory_key):
    if path:
        database = Path(path).resolve()
        return database.with_name(database.name + '.descriptions')
    return Path(tempfile.gettempdir()) / 'tuneconsole-descriptions' / memory_key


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


def publish(root, raw, *, age=None):
    encoded = document(raw)
    digest = hashlib.sha256(encoded).hexdigest()
    path = Path(root) / digest[:2] / (digest + '.json')
    fao.write(path, fao.Content(encoded, metadata=age, max_bytes=MAX_BYTES))
    return str(path), digest, len(encoded)


def _existing(path, *, with_age=False, digest=None):
    with fao.read(path, max_bytes=MAX_BYTES, digest=digest) as stream:
        encoded = stream.read(MAX_BYTES + 1)
        age = stream.info
    return (encoded, age) if with_age else encoded


def publish_reserved(root, identity, raw, *, age=None):
    encoded = document(raw)
    path = record_path(root, identity)
    with fao.prepare(path, fao.Content(encoded, metadata=age, max_bytes=MAX_BYTES)) as prepared:
        prepared.publish()
    return str(path), hashlib.sha256(encoded).hexdigest(), len(encoded)


def read(filename, digest, *, with_age=False):
    if record_id(filename) is None and Path(filename).stem != digest:
        raise ValueError('Album description file does not match its digest')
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
