"""Vibes admission uses the listener's saved progression."""
from yt_playlist.rec import account_growth


def allowed(store, now):
    return account_growth.retained_access(store, 'vibes')
