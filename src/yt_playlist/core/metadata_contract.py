"""Shared metadata admission rules, independent of evidence and file writers."""
import time
import json
from dataclasses import dataclass

from .metadata_values import RECORDING_FIELDS, ITEM_FIELDS


ACTIVE = 'metadata_runtime_active'
EXPIRY = 'metadata_expiry_checkpoint'
CAUGHT_UP = 'enrich_caught_up_at'
ALTERNATIVE_SECONDS = 7 * 86400
SUSTAINED_OUTAGE_FAILURES = 3
PROVIDER_FIELDS = (*RECORDING_FIELDS, *ITEM_FIELDS, 'year', 'art', 'isrc', 'mb_release_ids', 'cover_url', 'artist_credits')


@dataclass(frozen=True)
class Capture:
    entry: int
    recording: int
    video: str | None
    provider: str
    encoded: bytes
    run: str | None
    at: float

    @property
    def fields(self):
        return json.loads(self.encoded)


def clock(now):
    now = time.time() if now is None else now
    if type(now) not in (int, float) or not -1.7976931348623157e308 <= now <= 1.7976931348623157e308:
        raise ValueError('Metadata evidence time must be finite')
    return now
