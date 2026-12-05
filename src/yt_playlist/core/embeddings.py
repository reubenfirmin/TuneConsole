"""Canonical embedding owners and atomic publication of a single basis per space.

Text keys are accepted at the repository boundary. They are resolved before a
write; stored relationships and joins always use recording or artist IDs.
"""
import hashlib
import json
import math
import struct
import time
import uuid
from dataclasses import dataclass

from . import embedding_files
from yt_playlist.repos.embedding_file_references import (
    SPACES, count, current_orders, descriptor, head, install_publication as publish_prepared,
    owner, retracted_subjects, row_facts,
)


def version(name, settings):
    """Identify the actual encoder/objective, rather than just its dimensions."""
    kind, space, _table, _column = descriptor(name)
    if space.startswith('content'):
        raw = settings.get('rec_content_model' if kind == 'recording' else 'rec_artist_content_model')
        if not raw:
            return None
        basis = ['embedding-basis-1', kind, 'content', json.loads(raw)]
    else:
        inputs = settings.get('rec_fit_inputs' if kind == 'recording' else 'rec_artist_fit_inputs')
        if not inputs:
            return None
        basis = ['embedding-basis-1', kind, space, inputs,
                 (settings.get('rec_embed_method') or 'svd') if kind == 'recording' else 'svd',
                 (settings.get('rec_dim') or '48') if kind == 'recording' else '48']
    return hashlib.sha256(json.dumps(basis, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def dimensions(vector):
    if not isinstance(vector, bytes) or not vector or len(vector) % 4:
        raise ValueError('An embedding must contain complete float32 values')
    if any(not math.isfinite(value) for value, in struct.iter_unpack('=f', vector)):
        raise ValueError('An embedding must contain finite float32 values')
    return len(vector) // 4


def model_dimensions(name, settings):
    kind, space, _table, _column = descriptor(name)
    if not space.startswith('content'):
        return None
    raw = settings.get('rec_content_model' if kind == 'recording' else 'rec_artist_content_model')
    if not raw:
        return None
    model = json.loads(raw)
    return model['ncat'] + len(model['cont'])


def rows(conn, name, *, keys=None):
    kind, _space, _table, _column = descriptor(name)
    return embedding_files.load_many(conn, kind, row_facts(conn, name, keys=keys))


@dataclass(frozen=True)
class Publication:
    name: str
    model_version: str
    rows: tuple
    removed: tuple
    replace: bool
    now: float
    dimensions: int | None
    files: tuple | None


def prepare(conn, name, upserts, removed=(), *, replace=False, model_version=None, now=None):
    """Resolve owners, ordering and immutable bytes on the guarded reader."""
    kind, _space, _table, _column = descriptor(name)
    admitted, seen, size = [], set(), None
    for key, vector in upserts:
        subject = owner(conn, kind, key)
        if subject in seen:
            raise ValueError('Duplicate training vector owner')
        seen.add(subject)
        dim = dimensions(vector)
        if size is not None and dim != size:
            raise ValueError('Mixed dimensions in an embedding space')
        size = dim
        admitted.append((subject, vector))
    previous = head(conn, name)
    model_version = model_version or (previous[0] if previous and not replace else 'manual:' + uuid.uuid4().hex)
    now = time.time() if now is None else now
    if type(now) not in (int, float) or not math.isfinite(now):
        raise ValueError('Embedding publication time must be finite')
    retracted = retracted_subjects(conn, kind, removed)
    files = None
    if admitted:
        orders, order = {}, 0
        if not replace:
            subjects = [subject for subject, _vector in admitted]
            orders, order = current_orders(conn, name, subjects, retracted)
        # Retractions happen before appending new rows, as in the writer API.
        for subject in retracted:
            orders.pop(subject, None)
        values = []
        for subject, vector in admitted:
            previous_order = orders.get(subject)
            if previous_order is None:
                order += 1
            values.append((subject, vector, now, previous_order if previous_order is not None else order))
        files = embedding_files.prepare(conn, kind, size, values)
    return Publication(name, model_version, tuple(admitted), tuple(retracted), replace, now, size, files)


def publish(conn, name, upserts, removed=(), *, replace=False, model_version=None, now=None):
    """Caller owns the transaction; validate before removing the previous basis."""
    if not conn.in_transaction:
        raise RuntimeError('Embedding publication requires an outer transaction')
    publish_prepared(conn, prepare(conn, name, upserts, removed,
                                  replace=replace, model_version=model_version, now=now))
