"""Archived model bytes retained for historical prediction receipts and backup.

The retired Bayesian estimator is not loaded or run by this archive reader.
"""
import hashlib
import json
import math
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import fao, file_collection, file_paths
from .evidence_ledger import canonical
from .vibe_accuracy_files import VibeAccuracyFiles

MAX_BYTES = 16 * 1024 * 1024
FILE_KIND = 'vibe-model'


class VibeModelFiles:
    def __init__(self, root):
        self.root = Path(root)
        self.accuracy = VibeAccuracyFiles(self.root)

    def read(self, generation, file_id):
        return read(self.root, generation, file_id)

    @staticmethod
    def describe(value):
        return encode(value)

    def stage_reserved(self, identity, generation, raw):
        if hashlib.sha256(raw).hexdigest() != generation or len(raw) > MAX_BYTES:
            raise ValueError('Shared-model bytes changed after reservation')
        return ModelWrite(identity, generation, len(raw),
                          fao.prepare(self.root / relative(identity), fao.Content(raw, max_bytes=MAX_BYTES)))

    @contextmanager
    def collection(self):
        with file_collection.collector(self.root) as admitted:
            if not admitted:
                yield None
                return
            with file_collection.collection(self, self.root, name='.model-collection.json',
                    valid_shard=file_paths.is_shard_dir,
                    prefixes=('by-id',)) as work:
                yield ModelCollection(self.root, work)


@dataclass
class ModelWrite:
    file_id: int
    generation: str
    byte_size: int
    prepared: object

    def publish(self):
        self.prepared.publish()

    def close(self):
        self.prepared.close()


class ModelCollection:
    def __init__(self, root, cursor):
        self.root, self.cursor = root, cursor

    def generations(self, limit, *, state=None):
        yield from file_collection.step_cursor(self.cursor, limit, file_paths.parse_sharded_id, state=state)

    def created_at(self, identity):
        return fao.read(self.root / relative(identity)).info.mtime_ns / 1e9

    def remove(self, identity):
        path = self.root / relative(identity)
        return bool(fao.delete(path, missing_ok=True)) or not path.exists()

    def save(self):
        self.cursor.save()


def relative(identity):
    return file_paths.sharded_id_path(identity, error='Invalid shared vibe file identity')


def encode(value):
    validate_manifest(value)
    raw = canonical(value)
    if len(raw) > MAX_BYTES:
        raise fao.FileBudgetExceeded('Shared vibe generation exceeds artifact budget')
    return hashlib.sha256(raw).hexdigest(), raw


def read(root, generation, file_id):
    if not file_paths.is_hex_id(generation, 64):
        raise fao.CorruptFile('Invalid shared vibe generation identity')
    if file_id is None:
        raise fao.CorruptFile('Required shared vibe generation is missing')
    try:
        raw = fao.read(root / relative(file_id), max_bytes=MAX_BYTES, digest=generation).bytes
    except FileNotFoundError as exc:
        raise fao.CorruptFile('Required shared vibe generation is missing') from exc
    except fao.CorruptFile as exc:
        raise fao.CorruptFile('Shared vibe generation differs from its identity') from exc
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise fao.CorruptFile('Invalid shared vibe generation') from exc
    validate_manifest(value)
    return value


def validate_manifest(value):
    try:
        rows = value['inputs']
        if (value['format'] != 4 or not isinstance(value['vibe'], str) or not isinstance(rows, list)
                or not rows or len(rows) > 32768
                or len({row['recording'] for row in rows}) != len(rows)
                or len({row['measurement'] for row in rows}) != len(rows)
                or not isinstance(value['configuration'], dict)
                or any(type(row['measurement']) is not int or row['measurement'] < 1
                       or type(row['recording']) is not int or row['recording'] < 1
                       or not isinstance(row['artists'], list)
                       or row['artists'] != sorted(set(row['artists']))
                       or any(type(artist) is not int or artist < 1 for artist in row['artists'])
                       or not math.isfinite(row['score']) or not 0 <= row['score'] <= 1
                       or not math.isfinite(row['support']) or not 0 < row['support'] <= 1
                       or any(not isinstance(row[key], str) or not row[key]
                              for key in ('source','input_digest'))
                       or 'version' in row or '/' in row['source']
                       for row in rows)):
            raise ValueError('Invalid shared training manifest')
    except (KeyError, TypeError, ValueError) as exc:
        raise fao.CorruptFile('Invalid shared vibe generation') from exc


def measurement_ids(value):
    return [row['measurement'] for row in value['inputs']]


def receipt(generation, artists, mean_variance, new_track_variance, *, conditioning=None):
    if not file_paths.is_hex_id(generation, 64):
        raise ValueError('Invalid shared vibe generation identity')
    if (not isinstance(mean_variance, (int, float)) or not isinstance(new_track_variance, (int, float))
            or not 0 <= mean_variance <= new_track_variance < float('inf')):
        raise ValueError('Invalid joint vibe uncertainty')
    value = {'generation': generation, 'artists': sorted(set(artists)),
             'mean_variance': mean_variance, 'new_track_variance': new_track_variance}
    if conditioning is not None:
        if (not isinstance(conditioning, dict)
                or set(conditioning) not in ({'genre', 'album'}, {'genre', 'album', 'metadata_prior'})
                or any(conditioning[key] is not None and (not isinstance(conditioning[key], str) or not conditioning[key])
                       for key in ('genre', 'album'))
                or 'metadata_prior' in conditioning and (type(conditioning['metadata_prior']) not in (int, float)
                    or not math.isfinite(conditioning['metadata_prior']) or not 0 <= conditioning['metadata_prior'] <= 1)
                or len(canonical(conditioning)) > 2048):
            raise ValueError('Invalid joint target conditioning')
        value['conditioning'] = dict(conditioning)
    return value


def is_receipt(value):
    fields = {'generation', 'artists', 'mean_variance', 'new_track_variance'}
    return isinstance(value, dict) and set(value) in (fields, fields | {'conditioning'})
