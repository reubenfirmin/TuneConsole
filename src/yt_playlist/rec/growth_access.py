"""Destination names and access presentation over saved progression."""

from yt_playlist.core.onboarding_progress import MAIN_PATH

RETAINED_DESTINATIONS = {'directions': 'listening', 'album-choices': 'albums',
                         'radio': 'radio', 'tv': 'tv', 'discover': 'discover',
                         'vibes': 'vibes', 'recent': 'recent'}


def main_path_through(area):
    """Return the main-path areas already proven accessible by this destination."""
    destination = 'listening' if area == 'rediscover' else RETAINED_DESTINATIONS.get(area)
    if destination is None:
        return set()
    prefix = MAIN_PATH[:MAIN_PATH.index(destination) + 1]
    return {panel for panel, stop in RETAINED_DESTINATIONS.items() if stop in prefix}


def has_access(state, area):
    """Keep earned destinations open while their eligible output refreshes.

    Readiness still describes usable output and controls new-user progression.
    Historical use can retain access, but never asserts that output is ready.
    """
    if area == 'vibes':
        return state['vibes_ready'] or any(node['id'] == 'vibes' and node['unlocked']
                                         for node in state['nodes'])
    return state['ready_areas'].get(area, False) or any(
        node['unlocked'] and node['href'] == '/#'+area for node in state['nodes'])
