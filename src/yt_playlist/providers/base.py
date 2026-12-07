"""The provider interface the enrichment harness talks to, plus the shared result type it compares.

Each metadata provider exposes ``probe(track, store) -> EnrichmentResult`` that returns
what it found without applying catalog metadata. Its IAO may persist operational access state
such as a provider cooldown. The harness logs every finding, selects a track genre from
provider tags, and compares results across providers to surface disagreements. Field
comparison is declared in ``FIELD_SPECS`` so the harness stays provider-agnostic.

A "field" is a neutral concept name (``genre``, ``year``, ``bpm``, …), not a DB column. The store
layer maps it to a column (``year`` -> ``mb_year``). Fields absent from ``FIELD_SPECS`` are logged
and filled but never conflict-checked (e.g. single-source audio features can't disagree).
"""
import math
from dataclasses import dataclass, field
from typing import Protocol
from yt_playlist.util import genre_catalog
from yt_playlist.repos.metadata_observations import MetadataObservation
from yt_playlist.integrations.base import AccessState, CredentialedAccessState, RateLimiter


class LookupUnavailable(Exception):
    """Optional metadata could not be checked; this is not a confirmed absence."""


@dataclass
class EnrichmentResult:
    provider: str                       # "musicbrainz"
    fields: dict = field(default_factory=dict)   # only non-empty findings: {"genre": "Rock", ...}
    observations: tuple[MetadataObservation, ...] = ()
    deferred_reason: str = ''           # Local prerequisites; no request outcome or timed retry.
    genre_tags: tuple[str, ...] = ()     # Ranked raw labels about this recording, before catalog mapping.
    source_run_id: str | None = None     # Original run when a completed answer is reused.
    supporting_observations: dict[str, tuple[MetadataObservation, ...]] = field(default_factory=dict)


class Provider(Protocol):
    name: str

    def probe(self, track: dict, store) -> EnrichmentResult:
        """Return findings without applying them; the IAO owns access availability state."""
        ...

    def available(self, store) -> bool:
        """Is this provider usable right now (e.g. Last.fm has an API key)?"""
        ...

    def tripped(self) -> bool:
        """Is the integration boundary currently unavailable for another request?"""
        ...


class IAOProvider:
    """Shared access/available/tripped bindings around a module's `_iao` instance."""

    def __init__(self, get_iao, *, credential=None):
        self._get_iao = get_iao
        self._credential = credential

    def access(self, store=None):
        iao = self._get_iao()
        if self._credential is not None:
            state = CredentialedAccessState.for_store(store, self._credential(store))
        else:
            state = AccessState.for_store(store)
        return iao.context(state)

    def available(self, store=None) -> bool:
        if self._credential is not None:
            return self._credential(store)() is not None
        return bool(self._get_iao().configured)

    def tripped(self) -> bool:
        iao = self._get_iao()
        return not iao.availability().ready(iao.now())

# --- field comparison ---------------------------------------------------------------------------

class Discrete:
    """Two values agree iff equal (case-insensitively for strings)."""
    def agree(self, a, b) -> bool:
        if isinstance(a, str) and isinstance(b, str):
            return a.strip().casefold() == b.strip().casefold()
        return a == b

    def key(self, v):
        return v.strip().casefold() if isinstance(v, str) else v


class Numeric:
    """Two numbers agree iff within an absolute tolerance: trivial float drift isn't a conflict."""
    def __init__(self, tol):
        self.tol = tol

    def agree(self, a, b) -> bool:
        try:
            difference = abs(float(a) - float(b))
            return difference <= self.tol or math.isclose(difference, self.tol,
                                                         rel_tol=1e-12, abs_tol=1e-12)
        except (TypeError, ValueError):
            return a == b


class Genre(Discrete):
    """A parent and its subgenre are compatible; unrelated styles still disagree."""
    def agree(self, a, b) -> bool:
        return (super().agree(genre_catalog.canonical_name(a), genre_catalog.canonical_name(b))
                or genre_catalog.is_subgenre(a, b) or genre_catalog.is_subgenre(b, a))

# Only fields that >=2 providers can supply ever actually conflict; the rest are harmless to list.
FIELD_SPECS = {
    "genre": Genre(),
    "year": Discrete(),
    "music_key": Discrete(),
    "music_scale": Discrete(),
    "label": Discrete(),
    "bpm": Numeric(2.0),
    "danceability": Numeric(0.1),
}


def _empty(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def detect_conflicts(results) -> dict:
    """Given a list of EnrichmentResult for ONE track, return {field: candidates} for every
    conflict-checked field where >=2 providers returned disagreeing non-empty values.

    `candidates` is a list of {"provider", "value"} for all providers that had a value for the field
    (in result order), so the resolver UI can show every option, not just the disagreeing ones.
    Every pair must agree: a numeric chain whose endpoints exceed tolerance remains a conflict.
    """
    conflicts = {}
    for fname, spec in FIELD_SPECS.items():
        seen = [(r.provider, r.fields[fname]) for r in results
                if fname in r.fields and not _empty(r.fields[fname])]
        if len(seen) < 2:
            continue
        if any(not spec.agree(value, other)
               for index, (_, value) in enumerate(seen) for _, other in seen[index + 1:]):
            conflicts[fname] = [{"provider": p, "value": v} for p, v in seen]
    return conflicts


def conflict_plan(results, successful, complete):
    """Detached candidate refresh and agreement decisions for one captured pass."""
    conflicts = detect_conflicts(results)
    refreshed = {field: {result.provider for result in results if result.provider in successful
                         and field in result.fields and not _empty(result.fields[field])}
                 for field in conflicts}
    agreeing = ({field: {result.provider: result.fields[field] for result in results
                         if field in result.fields and not _empty(result.fields[field])}
                 for field in FIELD_SPECS if field not in conflicts} if complete else None)
    return conflicts, refreshed, agreeing


