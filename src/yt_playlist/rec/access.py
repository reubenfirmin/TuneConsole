"""Shared access decisions from saved onboarding progress."""
from yt_playlist.rec import account_growth, growth_access

DENIED_MESSAGE = 'This stop is still ahead on your journey. Open Your unlocks to see what is next.'


class AccessDenied(Exception):
    """Raised by `require` when `area` is not yet unlocked."""

    def __init__(self, area, message=DENIED_MESSAGE):
        self.area = area
        super().__init__(message)


def check(store, area, *, now, growth=None):
    """Use a supplied presentation or read the small saved progress file."""
    if growth is not None:
        return growth_access.has_access(growth, area)
    return account_growth.retained_access(store, area)


def require(store, area, *, now, growth=None):
    if not check(store, area, now=now, growth=growth):
        raise AccessDenied(area)
