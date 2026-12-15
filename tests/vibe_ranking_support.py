"""Build controlled Vibe fixtures with known artists, genres and scores."""
from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.rec import home_vibe, musical_character, musical_profiles, radio_intensity
from yt_playlist.rec.vibe_readiness_index import GENRE_RESERVE, POOL_LIMIT
from yt_playlist.rec.vibe_pools import attach_readiness, _LABELS


def _reserve(items, limit=POOL_LIMIT):
    """Cap ranked items, reserving room beyond one prolific artist's discography."""
    from yt_playlist.rec.artist_variety import Selection
    selected = Selection(8, limit, limit=limit)
    for item in items:
        check_cancellable_work()
        if selected.add(item):
            break
    return selected.finish()


def prepare(store, bundles, now):
    """Create test inputs for the requested menus."""
    unique = {item['key']: item for mid, bucket in bundles.items() if not mid.startswith('_')
              for items in bucket.values() for item in items if item.get('key')}
    identities = store.artists.track_keys(keys=unique)
    for mid, bucket in bundles.items():
        if not mid.startswith('_'):
            for lane, items in bucket.items():
                bucket[lane] = [{**item, 'artist_ids': sorted(identities.get(item['key'], ()))} for item in items]
    profiles = musical_character.load(store, list(unique))
    labels = {item.get('genre') for mid, bucket in bundles.items() if not mid.startswith('_')
              for items in bucket.values() for item in items}
    axes = store.genres.feature_axes(labels)
    prepare_values(bundles, profiles, axes)
    if bundles.get('_radio'):
        radio_intensity.prepare(store, bundles['_radio'], profiles, unique)
    bundles.setdefault('_meta', {})['musical_generation'] = musical_profiles.digest(
        sorted((key, (profile or {}).get('digest')) for key, profile in profiles.items()))
    return attach_readiness(store, bundles, now)


def prepare_values(bundles, profiles, axes):
    """Build the complete ranked reserves from detached pools and profile values."""
    labels = set()
    for mid, bucket in bundles.items():
        if mid.startswith('_'):
            continue
        for lane, items in bucket.items():
            labels.update(item.get('genre') for item in items)
            bucket[lane] = [{**item, 'musical': profiles.get(item['key'])} for item in items]
    pools = bundles.get('all', {})
    library = {item['key']: item for lane in ('explore', 'wheelhouse') for item in pools.get(lane, [])}
    menus, genre_menus = {}, {}
    # Every preset/lane sees the same taxonomy on this preparation snapshot.
    # A recording can have different provider labels across lanes; resolve them all.
    cuts = bundles.get('_meta', {}).get('year_cuts')
    band_pools = {}
    if cuts:
        for band in range(3):
            band_pools[f'temporal:{band}'] = [item for item in pools.get('temporal', [])
                if item.get('year') and (0 if int(item['year']) <= cuts[0]
                                        else 1 if int(item['year']) <= cuts[1] else 2) == band]
    for preset in home_vibe.PRESETS:
        menus[preset] = {}
        genre_menus[preset] = {}
        def priority(item):
            check_cancellable_work()
            return home_vibe.order_key(item, preset)
        for lane in (*_LABELS, *band_pools):
            candidates = {item['key']: item for item in band_pools.get(lane, pools.get(lane, []))}
            if lane in ('wheelhouse', 'explore'):
                # A strong musical match remains reachable when ordinary taste
                # neighborhoods did not admit it to this particular lane.
                candidates = {**{key: {**item, 'score': None} for key, item in library.items()}, **candidates}
            ranked = sorted(candidates.values(), key=priority)
            menus[preset][lane] = _reserve(ranked)
            # Keep the input's family encounter order for stable selection ties.
            families = {family: [] for item in candidates.values()
                        if (family := axes.get(item.get('genre'), ('', None))[0])}
            # Each family's order is the same stable order as the whole lane.
            # Retain all ranked candidates before applying either reserve cap.
            for item in ranked:
                check_cancellable_work()
                genre = item.get('genre')
                family = axes.get(genre, ('', None))[0]
                if family:
                    families[family].append(item)
            genre_menus[preset][lane] = {family: _reserve(items, GENRE_RESERVE) for family, items in families.items()}
    bundles['_vibes'] = {'version': home_vibe.VERSION, 'profile_version': musical_character.VERSION,
                         'pools': menus, 'genres': genre_menus}
    return bundles
