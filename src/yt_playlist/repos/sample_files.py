"""Immutable sample JSON files; SQLite retains only their collection identity."""
import hashlib
import json
from pathlib import Path
import tempfile
from urllib.parse import quote

from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core import fao, file_collection
from yt_playlist.core.sqlite_lifecycle import database_path

MAX_BYTES = 256 * 1024


def directory(conn, memory_key=None):
    path = database_path(conn)
    return root_for_database(path, memory_key)


def root_for_database(path, memory_key=None):
    if path:
        return Path(path).resolve().parent / 'sample-attributes'
    if memory_key is None:
        return Path(tempfile.mkdtemp(prefix='tuneconsole-samples-'))
    return Path(tempfile.gettempdir()) / 'tuneconsole-samples' / memory_key


class SampleFiles:
    def __init__(self, root):
        self.root = root

    def retained(self):
        return file_collection.retained_reader(self.root)

    def read(self, reference):
        if Path(reference['filename']) != record_path(self.root, reference['id']):
            raise ValueError('Sample file does not match its collection identity')
        return read(reference['filename'], expected={name: reference[name]
                    for name in ('id', 'run_id', 'point', 'video_id')},
                    digest=reference['content_digest'])

    def reference(self, sample):
        encoded = _capture_bytes(sample)
        return dict(filename=str(record_path(self.root, sample['id'])),
                    content_digest=hashlib.sha256(encoded).hexdigest())

    def matches_reference(self, reference, sample):
        return (Path(reference['filename']) == record_path(self.root, sample['id'])
                and reference['content_digest'] == hashlib.sha256(_capture_bytes(sample)).hexdigest())

    def publish_reserved(self, reference, sample):
        encoded = _capture_bytes(sample)
        if not self.matches_reference(reference, sample):
            raise ValueError('Sample file does not match its reserved content')
        fao.write(reference['filename'], fao.Content(encoded, max_bytes=MAX_BYTES))


def _capture_bytes(sample):
    encoded = canonical(sample)
    if len(encoded) > MAX_BYTES:
        raise ValueError('Sample file exceeds the input byte budget')
    return encoded


def record_path(root, sample_id):
    if not isinstance(sample_id, str):
        raise ValueError('Invalid sample file identity')
    identity = quote(sample_id, safe='').replace('.', '%2E')
    if not identity or len(identity) > 240:
        raise ValueError('Invalid sample file identity')
    shard = sample_id.encode('utf-8')[:1].hex()
    return Path(root) / 'by-id' / shard / (identity + '.json')


def read(filename, *, expected=None, max_bytes=MAX_BYTES, digest=None):
    """Decode a managed capture or a detached experiment copy."""
    try:
        encoded = fao.read(filename, max_bytes=max_bytes, digest=digest).bytes
    except fao.FileBudgetExceeded as exc:
        raise ValueError('Sample file exceeds the input byte budget') from exc
    except fao.CorruptFile as exc:
        raise ValueError('Sample file does not match its content hash') from exc
    sample = json.loads(encoded)
    if not isinstance(sample, dict) or any(sample.get(key) != value for key, value in (expected or {}).items()):
        raise ValueError('Sample file does not match its collection identity')
    return sample
