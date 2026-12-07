"""Archived model bytes retained for historical prediction receipts and backup.

The retired Bayesian estimator is not loaded or run by this archive reader.
"""
import hashlib
import json
import math
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import fao, file_collection
from .evidence_ledger import canonical
from .vibe_accuracy_files import VibeAccuracyFiles

MAX_BYTES = 16 * 1024 * 1024
FILE_KIND = 'vibe-model'
HEAD_PREFIX = 'rec_vibe_joint_head_'
STATE_PREFIX = 'rec_vibe_joint_state_'
REVISION = 'rec_vibe_joint_revision'
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')


class VibeModelFiles:
    def __init__(self, root):
        self.root = Path(root)
        self.accuracy = VibeAccuracyFiles(self.root)

    def read(self, generation, file_id=None):
        return read(self.root, generation, file_id)

    def exists(self, generation, file_id=None):
        return (self.root / relative(file_id or generation)).is_file()

    def stage(self, value):
        return stage(self.root, value)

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
            with file_collection.collection(self.root, self.root, name='.collection.json',
                    valid_shard=lambda name: bool(re.fullmatch('[0-9a-f]{2}', name)),
                    prefixes=('', 'by-id')) as work:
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
        self.cursor.finished = False
        for _ in range(limit):
            path = self.cursor.next()
            if self.cursor.finished:
                return
            if path is not None and path.stem.isdecimal():
                identity = int(path.stem)
                if identity > 0 and path.relative_to(self.root) == relative(identity):
                    yield identity
                continue
            if (path is not None and path.suffix == '.json' and _DIGEST.fullmatch(path.stem)
                    and path.relative_to(self.root) == relative(path.stem)):
                yield path.stem
        if state is not None and not self.cursor.finished:
            state['more'] = True

    def created_at(self, generation):
        return fao.read(self.root / relative(generation)).info.mtime_ns / 1e9

    def remove(self, generation):
        path = self.root / relative(generation)
        return bool(fao.delete(path, missing_ok=True)) or not path.exists()

    def save(self):
        self.cursor.save()


def relative(generation):
    if type(generation) is int and generation > 0:
        return Path('by-id', f'{generation % 256:02x}', f'{generation}.json')
    if not isinstance(generation, str) or not _DIGEST.fullmatch(generation):
        raise ValueError('Invalid shared vibe generation identity')
    return Path(generation[:2], generation + '.json')


def encode(value):
    raw = canonical(value)
    if len(raw) > MAX_BYTES:
        raise fao.FileBudgetExceeded('Shared vibe generation exceeds artifact budget')
    return hashlib.sha256(raw).hexdigest(), raw


def read(root, generation, file_id=None):
    try:
        raw = fao.read(root / relative(file_id if file_id is not None else generation),
                       max_bytes=MAX_BYTES, digest=generation).bytes
    except FileNotFoundError as exc:
        raise fao.CorruptFile('Required shared vibe generation is missing') from exc
    except fao.CorruptFile as exc:
        raise fao.CorruptFile('Shared vibe generation differs from its identity') from exc
    try:
        value = json.loads(raw)
        rows = value['inputs']
        if (value['format'] not in (1, 2, 3, 4) or not isinstance(value['vibe'], str) or not isinstance(rows, list)
                or not rows or len(rows) > (1024 if value['format'] == 1 else 32768)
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
                       for row in rows)):
            raise ValueError('Invalid shared training manifest')
    except (KeyError, TypeError, ValueError) as exc:
        raise fao.CorruptFile('Invalid shared vibe generation') from exc
    # The digest verifies the original bytes. Retired score labels do not
    # describe the measurement and need no historical file conversion.
    for item in rows:
        item.pop('version', None)
        item['source'] = item['source'].split('/', 1)[0]
    return value


def stage(root, value):
    generation, raw = encode(value)
    path = root / relative(generation)
    source = fao.read(path, max_bytes=MAX_BYTES) if path.is_file() else None
    if source is not None:
        try:
            if source.bytes == raw:
                return generation, None
        except (OSError, ValueError):
            pass
    return generation, fao.prepare(path, source.replacing(raw) if source is not None else raw)


def measurement_ids(value):
    return [row['measurement'] for row in value['inputs']]


def receipt(generation, artists, mean_variance, new_track_variance, *, conditioning=None):
    relative(generation)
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
