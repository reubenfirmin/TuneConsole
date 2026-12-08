"""Playback observations and maintenance state for isolated feedback checks."""
from contextlib import contextmanager


@contextmanager
def paused_recording(store):
    previous = getattr(store, 'activity_paused', False)
    store.activity_paused = True
    try:
        yield
    finally:
        store.activity_paused = previous


def event(position):
    return {'kind': 'next', 'videoId': 'song', 'position': position, 'duration': 180}
