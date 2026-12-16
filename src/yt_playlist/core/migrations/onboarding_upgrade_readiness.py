"""Menu capacities used by the former onboarding projection."""
MIN_MIXES = 4
POOL_TRACKS = MIN_MIXES * 12
MIN_ALBUMS = 2
MIN_RADIO_SEEDS = 4
MIN_STORY_GROUPS = 3


def discover(collections):
    return (len(collections.get('discovery_tracks', ())) >= 10
            or len(collections.get('discovery_albums', ())) >= 3)


def revisit(collections):
    return (len(collections.get('rediscover', ())) >= 2 or len(collections.get('rediscover_albums', ())) >= 3
            or len(collections.get('rediscover_tracks', ())) >= 12)
