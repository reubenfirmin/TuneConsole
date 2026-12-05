"""Complete ranked membership with explicit numerical filtering dependencies.

Pool content contains canonical recording IDs, ranks and scores. Display fields
and musical measurements remain with their catalog and recording-vibe owners.
"""
from dataclasses import dataclass
from itertools import chain
import hashlib
import math

from .evidence_ledger import canonical

FORMAT = 'recommendation-pool-2'
MAX_POOL_BYTES = 32 * 1024 * 1024
MAX_CANDIDATES = 250000
PURPOSES = frozenset({'card', 'radio', 'ppr', 'vibe', 'temporal', 'fresh'})


def _digest(rows):
    hashed = hashlib.sha256()
    for row in rows:
        hashed.update(row)
        hashed.update(b'\n')
    return hashed.hexdigest()


@dataclass(frozen=True)
class Candidate:
    recording_id: int
    score: float | None = None
    intensity_band: int | None = None
    genre_key: str | None = None


@dataclass(frozen=True)
class UnresolvedCandidate:
    raw_key: str
    score: float | None = None
    intensity_band: int | None = None
    genre_key: str | None = None


@dataclass(frozen=True)
class Pool:
    pool_key: str
    input_fingerprint: str
    purpose: str
    candidates: tuple[Candidate | UnresolvedCandidate, ...]
    content_digest: str


def header(pool):
    return _header(pool, len(pool.candidates))


def _header(pool, count):
    return canonical([FORMAT, pool.pool_key, pool.input_fingerprint, pool.purpose, count])


def rows(pool):
    yield header(pool)
    for rank, candidate in enumerate(pool.candidates):
        yield canonical([owner(candidate), rank, candidate.score, candidate.intensity_band, candidate.genre_key])


def owner(candidate):
    return ['unresolved', candidate.raw_key] if isinstance(candidate, UnresolvedCandidate) else ['recording', candidate.recording_id]


def prepare(pool_key, input_fingerprint, purpose, candidates):
    return prepare_with_size(pool_key, input_fingerprint, purpose, candidates)[0]


def validate(pool):
    """Verify the complete content and return its encoded size for plan admission."""
    actual, size = prepare_with_size(pool.pool_key, pool.input_fingerprint,
                                     pool.purpose, pool.candidates)
    if actual != pool:
        raise ValueError('Recommendation pool content identity changed')
    return size


def prepare_with_size(pool_key, input_fingerprint, purpose, candidates):
    """Prepare an immutable pool and count its encoded bytes in the same pass."""
    if (not isinstance(pool_key, str) or not pool_key or len(pool_key.encode()) > 1024
            or not isinstance(input_fingerprint, str) or len(input_fingerprint) != 64
            or any(c not in '0123456789abcdef' for c in input_fingerprint) or purpose not in PURPOSES):
        raise ValueError('Invalid recommendation pool inputs')
    normalized, identities, used = [], set(), 0

    def admitted_rows():
        nonlocal used
        for candidate in candidates:
            if not isinstance(candidate, (Candidate, UnresolvedCandidate)):
                raise ValueError('Recommendation candidates require typed canonical owners')
            kind, identity = owner(candidate)
            score, band, genre = candidate.score, candidate.intensity_band, candidate.genre_key
            if (kind == 'recording' and (type(identity) is not int or identity < 1)
                    or kind == 'unresolved' and (not isinstance(identity, str) or not identity or len(identity.encode()) > 1024)
                    or (kind, identity) in identities
                    or score is not None and (type(score) not in (int, float) or not math.isfinite(score))
                    or band is not None and (purpose != 'radio' or type(band) is not int or not 0 <= band <= 50)
                    or (band is None) != (genre is None)
                    or genre is not None and (not isinstance(genre, str) or len(genre.encode()) > 1024)):
                raise ValueError('Invalid or duplicate recommendation candidate')
            score = (float(score) if score else 0.0) if score is not None else None
            normalized.append(type(candidate)(identity, score, band, genre))
            identities.add((kind, identity))
            row = canonical([[kind, identity], len(normalized) - 1, score, band, genre])
            used += len(row)
            if used > MAX_POOL_BYTES or len(normalized) > MAX_CANDIDATES:
                raise ValueError('Recommendation pool exceeds its admitted membership budget')
            yield row

    value = Pool(pool_key, input_fingerprint, purpose, (), '')
    if type(candidates) in (tuple, list):
        # The count is already known: admission and hashing stream the same
        # bytes once, retaining neither encoded rows nor a second encoded pool.
        count = len(candidates)
        encoded_header = _header(value, count)
        digest = _digest(chain((encoded_header,), admitted_rows()))
        if len(normalized) != count:
            raise ValueError('Recommendation candidate input changed during admission')
    else:
        # Unknown-length iterables still stop on the first excess row. Do not
        # exhaust or materialize an unbounded input just to learn its count.
        for _ in admitted_rows():
            pass
        value = Pool(pool_key, input_fingerprint, purpose, tuple(normalized), '')
        encoded_header = header(value)
        digest = _digest(rows(value))
    prepared = Pool(pool_key, input_fingerprint, purpose,
                    tuple(normalized), digest)
    return prepared, used + len(encoded_header)


