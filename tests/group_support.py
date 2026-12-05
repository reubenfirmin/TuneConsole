"""Small independently prepared musical corpora; no captured user library data."""
from dataclasses import replace
from types import SimpleNamespace

from yt_playlist.rec import group_similarity, musical_profiles


def recordings(spec):
    result = []
    for genre, size, character in spec:
        profile = musical_profiles.resolve([], genre=genre, overrides={
            'mood_relaxed': 1 - character, 'mood_aggressive': character,
            'instrumental': character, 'danceability': character, 'bpm': 80 + 80 * character})
        for i in range(size):
            result.append(group_similarity.recording(f'{genre}:{character}:{i}',
                {'genre': genre, 'year': str(1980 + 10 * (i % 4))}, profile))
    return result


def publish_keyed(store, groups, *, now=1):
    """Publish fixtures with known catalog keys and distinct musical regions."""
    tracks = []
    for genre, keys, character in groups:
        tracks.extend(replace(track, key=key) for key, track in zip(
            keys, recordings([(genre, len(keys), character)])))
    publish_current(store, tracks, now=now)
    from yt_playlist.repos import live_group_queries
    return live_group_queries.member_keys(store.conn)


def publish_current(store, tracks, *, now=1):
    """Seed the current flat partition from real Library recording inputs."""
    from yt_playlist.rec import live_group_seed
    from yt_playlist.repos import live_group_queries

    prepared = live_group_seed.plan([SimpleNamespace(sound=track) for track in tracks])
    library = {key: (recording_id,) for recording_id, key in store.conn.execute(
        'SELECT id,identity_key FROM recordings')}
    with store.conn:
        live_group_queries.ensure_scoped_rows(store.conn)
        assert live_group_seed.publish(store.conn, prepared, library, now)
    return store.taste_groups.head()


def library(store, *, house=32, jazz=32):
    """Seed two current likeness groups and usable Home pools."""
    from tests.recommendation_support import publish_bundles, seed_publication_subjects
    from yt_playlist.repos import artist_catalog
    from yt_playlist.core.db_writes import atomic_write

    tracks = recordings([('House', house, .1), ('Jazz', jazz, .9)])
    pool = []
    for index, track in enumerate(tracks):
        pool.append({'key': track.key, 'title': f'Song {index}',
                     'artist': f'Artist {index // 2}', 'album': f'Album {index // 2}',
                     'video_id': f'v{index}', 'thumbnail': '',
                     'genre': track.genre, 'year': 2000})
    seed_publication_subjects(store, [{**track, 'year': None} for track in pool])
    with atomic_write(store):
        for row in store.conn.execute('SELECT id,artist FROM recordings'):
            artist_catalog.observe(store.conn, row['id'], row['artist'])
    head = publish_current(store, tracks)
    publish_bundles(store, {'all': {'wheelhouse': pool, 'explore': pool,
        'comfort': pool, 'fresh': []},
        '_meta': {'full_pools': True, 'comfort_pool': len(pool)}}, 1050)
    return tracks, head
