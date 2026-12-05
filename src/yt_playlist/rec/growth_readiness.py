"""Capacity rules over the candidates a feature producer has already prepared."""
MIN_DISCOVER_TRACKS = 10
MIN_DISCOVER_ALBUMS = 3
MIN_REVISIT_TRACKS = 12


def discover(collections):
    return (len(collections.get('discovery_tracks', ())) >= MIN_DISCOVER_TRACKS
            or len(collections.get('discovery_albums', ())) >= MIN_DISCOVER_ALBUMS)


def revisit(collections):
    return (len(collections.get('rediscover', ())) >= 2
            or len(collections.get('rediscover_albums', ())) >= 3
            or len(collections.get('rediscover_tracks', ())) >= MIN_REVISIT_TRACKS)
