"""Shared exponential retry, deferral, and cooldown schedule state."""
from dataclasses import dataclass


@dataclass
class RetrySchedule:
    dirty: bool = False
    failures: int = 0
    deferrals: int = 0
    retry_at: float = 0.0
    attempted_at: float = float('-inf')
    minimum_interval: float = 0.0
    base: float = 1.0
    cap: float = 30.0
    exponent_cap: int = 5
    defer_base: float = 5.0
    defer_cap: float = 60.0
    defer_exponent_cap: int = 4

    def due(self, now: float) -> bool:
        return now >= self.retry_at

    def remaining(self, now: float) -> float:
        return max(0.0, self.retry_at - now)

    def started(self, now: float) -> None:
        self.attempted_at = now
        self.retry_at = max(self.retry_at, now + self.minimum_interval)

    def failed(self, now: float, *, base=None, cap=None, exponent_cap=None) -> float:
        self.failures += 1
        b = self.base if base is None else base
        c = self.cap if cap is None else cap
        e = self.exponent_cap if exponent_cap is None else exponent_cap
        backoff = min(c, b * 2 ** min(self.failures - 1, e))
        self.retry_at = max(self.attempted_at + self.minimum_interval, now + backoff)
        self.dirty = True
        return backoff

    def deferred(self, now: float, *, base=None, cap=None, exponent_cap=None, delay=None) -> float:
        """Deferrals pace retriable churn without inflating failure counts."""
        if delay is not None:
            wait = delay
        else:
            self.deferrals += 1
            b = self.defer_base if base is None else base
            c = self.defer_cap if cap is None else cap
            e = self.defer_exponent_cap if exponent_cap is None else exponent_cap
            wait = min(c, b * 2 ** min(self.deferrals - 1, e))
        self.retry_at = max(self.retry_at, self.attempted_at + self.minimum_interval, now + wait)
        self.dirty = True
        return wait

    def succeeded(self, now: float | None = None, *, cooldown: float = 0.0) -> None:
        self.failures = 0
        self.deferrals = 0
        self.dirty = False
        floor = max(0.0, self.attempted_at + self.minimum_interval)
        self.retry_at = max(floor, now + cooldown) if (now is not None and cooldown) else floor

    def bypass_cooldown(self) -> None:
        if not self.failures:
            self.retry_at = 0.0
