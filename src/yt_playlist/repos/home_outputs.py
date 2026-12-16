"""Replaceable Home display publications with explicit retained evidence roots."""
from dataclasses import dataclass
import hashlib
import json
import math

from yt_playlist.core import bounded_json, fao, json_cache
from yt_playlist.repos import publication_files
from yt_playlist.repos import recommendation_outputs as files
from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.recommendation_content import read_preview_part

SURFACES = frozenset({'album_prepared', 'adaptive_group_preview',
                      'home_discovery', 'home_revisit', 'into_recently', 'trend_rollups', 'cleanup'})
PREFIX = publication_files.HOME
MAX_BYTES = 8 * 1024 * 1024
MAX_DECODED_BYTES = 16 * 1024 * 1024
PART_CHARACTERS = 512 * 1024


@dataclass(frozen=True)
class Prepared:
    surface: str
    raw: str
    value: object
    digest: str
    parts: tuple
    built_at: float | None
    schema: int | None
    generation: str | None
    mix_regions: int
    byte_size: int


@dataclass(frozen=True)
class Manifest:
    publication_id: int
    digest: str
    size: int
    parts: list
    schema: int | None = None


def prepare(surface, raw, at):
    if surface not in SURFACES or not isinstance(raw, str) or not 0 < len(raw.encode()) <= MAX_BYTES:
        raise ValueError('Invalid Home display publication or size')
    if at is not None and (type(at) not in (int, float) or not math.isfinite(at)):
        raise ValueError('Invalid Home display observation time')
    value = files.decode_json(raw)
    if isinstance(value, dict) and value.get(json_cache.MARKER) == json_cache.LEGACY_FORMAT:
        # Validate numbers as the bounded decoder reads them. Explicit menus
        # carry complete profiles; walking every scalar again adds foreground
        # work without establishing any additional publication invariant.
        value = bounded_json.loads(json_cache.unpack(value.get('json'), max_bytes=MAX_DECODED_BYTES), finite=True)
    elif isinstance(value, dict) and value.get(json_cache.MARKER) == json_cache.FORMAT:
        value = json_cache.decode(raw, max_bytes=MAX_DECODED_BYTES)
        _validate_numbers(value)
    metadata = value if isinstance(value, dict) else {}
    schema = metadata.get('schema')
    generation = metadata.get('generation')
    if (schema is not None and (type(schema) is not int or schema < 0)
            or generation is not None and (not isinstance(generation, str) or not 0 < len(generation.encode()) <= 1024)):
        raise ValueError('Invalid Home display identity')
    menus = metadata.get('menus', {}) if surface == 'adaptive_group_preview' else {}
    if not isinstance(menus, dict):
        raise ValueError('Invalid adaptive mix regions')
    regions = sum(len(menus.get(lane, [])) for lane in ('wheelhouse', 'explore', 'comfort', 'temporal'))
    sections = (raw[start:start + PART_CHARACTERS] for start in range(0, len(raw), PART_CHARACTERS))
    parts = tuple(files.encode(surface, str(position), section) for position, section in enumerate(sections))
    if len(parts) > 128:
        raise ValueError('Home display exceeds its part count')
    encoded = raw.encode()
    return Prepared(surface, raw, value, hashlib.sha256(encoded).hexdigest(), parts, at, schema, generation, regions, len(encoded))


def _validate_numbers(value):
    pending, visited = [value], 0
    while pending:
        item = pending.pop()
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError('Non-finite number in prepared output')
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        visited += 1
        if visited % 128 == 0:
            check_cancellable_work()


def encoded(conn, surface):
    captured = manifest(conn, surface)
    if captured is None:
        return None
    return read_manifest(surface, captured.digest, captured.size, captured.parts)


def publication_id(conn, surface):
    """Identify an existing display offer without reading its files."""
    row = publication_files.fields(conn, PREFIX + surface, 'id')
    return row[0] if row else None


def manifest(conn, surface):
    """Capture SQL metadata only; opening the selected files belongs to callers."""
    doc = publication_files.document(conn, PREFIX + surface)
    if doc is None:
        return None
    identity = doc.get('id')
    digest = doc.get('content_digest')
    size = doc.get('total_bytes')
    count = doc.get('part_count')
    schema = doc.get('schema_version')
    parts = [tuple(part[2:6]) for part in (doc.get('files') or ())]
    if [part[0] for part in parts] != list(map(str, range(count))):
        raise ValueError('Incomplete Home display parts')
    return Manifest(identity, digest, size, parts, schema)


def read_parts(surface, parts):
    return [files.read(*part[1:], surface=surface, chunk_key=part[0]) for part in parts]


def read_manifest(surface, digest, size, parts):
    try:
        if surface == 'adaptive_group_preview':
            return ''.join(read_preview_part(filename, length, chunk) for chunk, filename, _, length in parts)
        raw = ''.join(read_parts(surface, parts))
    except (OSError, ValueError, fao.FileChanged):
        return None
    encoded = raw.encode()
    if len(encoded) != size or hashlib.sha256(encoded).hexdigest() != digest:
        raise ValueError('Home display differs from its publication digest')
    return raw


def checkpoint(conn):
    row = publication_files.fields(conn, PREFIX + 'adaptive_group_preview', 'schema_version',
                                   'generation_key', 'mix_regions', 'id')
    return dict(zip(('schema', 'generation', 'mix_regions', 'publication_id'), row)) if row else None


def present(conn, surface):
    row = publication_files.fields(conn, PREFIX + surface, 'has_content')
    return bool(row and row[0])


def clear(conn, surfaces=SURFACES):
    if not conn.in_transaction:
        raise ValueError('Home display invalidation requires the outer transaction')
    if set(surfaces) - SURFACES:
        raise ValueError('Unknown Home display invalidation owner')
    for surface in surfaces:
        publication_files.clear(conn, PREFIX + surface)
