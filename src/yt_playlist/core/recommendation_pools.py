"""Changes to individual songs in current recommendation lists."""
from dataclasses import dataclass


@dataclass(frozen=True)
class RankingChange:
    """One song's placement in a list. A missing order key removes it."""
    recording_id: int
    order_key: float | None
    score: float | None = None
    reason: str | None = None
    lane: str | None = None
    intensity_band: int | None = None
    genre_key: str | None = None


