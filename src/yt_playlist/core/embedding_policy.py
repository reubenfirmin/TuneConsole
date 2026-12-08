"""Pure embedding space descriptors, version hashing and vector validation."""
from dataclasses import dataclass
import hashlib
import json
import math
import struct

# These names are the fitter's existing message fields, not SQL identifiers.
SPACES = {
    'rec_vectors': ('recording', 'collaborative'),
    'rec_content_vectors': ('recording', 'content_library'),
    'rec_discovered_content_vectors': ('recording', 'content_discovery'),
    'rec_artist_vectors': ('artist', 'collaborative'),
    'rec_artist_content_vectors': ('artist', 'content'),
}


def relation(kind):
    """Return the fixed SQL table name for an embedding subject kind."""
    if kind not in ('recording', 'artist'):
        raise ValueError('Invalid embedding kind')
    return f'{kind}_embedding_files'


def descriptor(name):
    try:
        kind, space = SPACES[name]
    except KeyError:
        raise ValueError('Invalid training model table') from None
    table = relation(kind)
    return kind, space, table, f'{kind}_id'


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
