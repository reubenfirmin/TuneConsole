"""Bounded recommendation documents and ID paths, with no database access."""
import hashlib
import json
import math
from pathlib import Path

from . import fao
from .bounded_json import decode_json
from .file_paths import document_record_id as record_id, document_record_path as record_path
from .evidence_ledger import canonical

FORMAT = 'prepared-recommendation-output-1'
MAX_BYTES = 1024 * 1024
FILE_KIND = 'recommendation-output'
FILE_IDENTITY = 'subject_id'


def finite(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('Expected a finite numeric timestamp')
    return value


def encode(surface, chunk_key, value):
    if (not isinstance(surface, str) or not surface or len(surface.encode()) > 1024
            or not isinstance(chunk_key, str) or len(chunk_key.encode()) > 1024):
        raise ValueError('Invalid prepared output owner')
    encoded = canonical({'format': FORMAT, 'surface': surface, 'chunk_key': chunk_key, 'output': value})
    if len(encoded) > MAX_BYTES:
        raise ValueError('Prepared output exceeds its chunk byte budget')
    return encoded


def decode(encoded, surface=None, chunk_key=None, *, require_canonical=True):
    document = json.loads(encoded)
    if (not isinstance(document, dict) or set(document) != {'format', 'surface', 'chunk_key', 'output'}
            or document['format'] != FORMAT or not isinstance(document['surface'], str) or not document['surface']
            or not isinstance(document['chunk_key'], str) or require_canonical and canonical(document) != encoded
            or surface is not None and document['surface'] != surface
            or chunk_key is not None and document['chunk_key'] != chunk_key):
        raise ValueError('Unsupported prepared output document or owner')
    return document


def read_preview_part(filename, size, chunk_key):
    if record_id(filename) is None or type(size) is not int or not 0 < size <= MAX_BYTES:
        raise ValueError('Invalid preview part size')
    encoded = fao.read_cache(filename, max_bytes=size)
    if len(encoded) != size:
        raise ValueError('Incomplete preview part')
    value = decode(encoded, 'adaptive_group_preview', chunk_key, require_canonical=False)['output']
    if not isinstance(value, str):
        raise ValueError('Invalid preview part')
    return value


def describe(encoded):
    if not isinstance(encoded, bytes) or not 0 < len(encoded) <= MAX_BYTES:
        raise ValueError('Invalid prepared output bytes')
    decode(encoded)
    return hashlib.sha256(encoded).hexdigest(), len(encoded)


def read_encoded(filename, digest, size, *, surface=None, chunk_key=None, with_age=False, validate_document=True):
    if record_id(filename) is None:
        raise ValueError('Invalid prepared output path')
    return read_document(filename, digest, size, surface=surface, chunk_key=chunk_key,
                         with_age=with_age, validate_document=validate_document)


def read_document(filename, digest, size, *, surface=None, chunk_key=None, with_age=False, validate_document=True):
    if type(size) is not int or not 0 < size <= MAX_BYTES:
        raise ValueError('Invalid prepared output byte range')
    path = Path(filename)
    try:
        with fao.read(path, max_bytes=size, digest=digest) as stream:
            age = stream.info
            encoded = stream.read(size + 1)
    except (fao.CorruptFile, fao.FileBudgetExceeded) as exc:
        raise ValueError('Prepared output does not match its digest') from exc
    if len(encoded) != size:
        raise ValueError('Prepared output does not match its digest')
    if validate_document:
        decode(encoded, surface, chunk_key, require_canonical=False)
    return (encoded, age) if with_age else encoded


def read(filename, digest, size, *, surface, chunk_key):
    if type(size) is not int or not 0 < size <= MAX_BYTES:
        raise ValueError('Invalid prepared output byte range')
    encoded = read_encoded(filename, digest, size, validate_document=False)
    return decode(encoded, surface, chunk_key, require_canonical=False)['output']
