"""Choice evidence records stable group IDs in captured descriptors.

Current group membership can change after an offer. The captured descriptor
preserves what the listener saw without retaining a historical graph.
"""
import hashlib
import json
import math
from dataclasses import dataclass

from .evidence_ledger import canonical

KINDS = frozenset({'offer', 'response', 'comparison', 'prepared', 'pending', 'checkpoint'})


def references(context):
    if not isinstance(context, dict):
        raise ValueError('Musical group evidence context must be an object')
    # Choice attribution reads the captured descriptor. Current membership is
    # mutable, so a served group ID never retains a historical group snapshot.
    return None, []


@dataclass(frozen=True)
class Owner:
    kind: str
    identity: str
    generation: str | None
    versions: tuple
    digest: str
    created_at: float


def prepare(kind, identity, context, created_at):
    if (kind not in KINDS or not isinstance(identity, str) or not identity
            or type(created_at) not in (int, float) or not math.isfinite(created_at)):
        raise ValueError('Invalid musical group evidence owner')
    generation, versions = references(context)
    digest = hashlib.sha256(canonical([generation, versions])).hexdigest()
    return Owner(kind, identity, generation, tuple(versions), digest, created_at)
