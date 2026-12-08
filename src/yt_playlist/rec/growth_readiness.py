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


def achievements(created, likes, measured):
    items = [
        {'id': 'playlist', 'label': 'Make it yours', 'count': created, 'goal': 1,
         'detail': 'Save your first playlist from a set you enjoy.'},
        {'id': 'likes', 'label': 'A set of favorites', 'count': likes, 'goal': 12,
         'detail': 'Like twelve songs as you listen.'},
        {'id': 'audio', 'label': 'Hear the detail', 'count': measured, 'goal': 12,
         'detail': 'Play music with TuneConsole open while we learn how twelve songs sound.'}]
    for item in items:
        item['complete'] = item['count'] >= item['goal']
    return items
