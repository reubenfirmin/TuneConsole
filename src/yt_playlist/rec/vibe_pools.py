"""Read current Vibe rankings and assemble cards from eligible songs."""
from dataclasses import dataclass
from types import MappingProxyType

from yt_playlist.core import json_cache
from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.db_revisions import column_group_reads
from yt_playlist.util.version_policy import VersionSelection
from yt_playlist.rec import home_vibe, musical_character, rec_params
from yt_playlist.rec.eligibility import home_exclusions
from yt_playlist.rec.vibe_readiness_index import POOL_LIMIT
from yt_playlist.util.matching import normalize

_LABELS = {'wheelhouse': 'More in your wheelhouse', 'explore': 'From your catalog',
           'fresh': 'Fresh songs', 'comfort': 'Comfort listening'}


@dataclass(frozen=True)
class _Catalog:
    """Immutable scalar SQL rows shared by dependency-tracked readers."""
    groups: tuple

    def __post_init__(self):
        object.__setattr__(self, 'groups', tuple(
            MappingProxyType({key: MappingProxyType({field: tuple(value) if field == 'artist_ids' else value
                for field, value in row.items()}) for key, row in group.items()})
            for group in self.groups))

    def __deepcopy__(self, memo):
        # The query projections contain only SQLite scalars. Neither the maps
        # nor their rows can change, so detached readers can share their value.
        return self


def attach_readiness(store, bundles, now, *, profile_state=None):
    from yt_playlist.rec import mix_tuning, vibe_readiness_index
    request = mix_tuning.genre_request(store, now)
    filters = ((request.get('include_genres', ()), request.get('avoid_genres', ()))
               if mix_tuning.genre_active(store, request) else ((), ()))
    readiness = vibe_readiness_index.prepare(bundles, include_genres=any(filters), genre_request=filters)
    readiness['profile_state'] = profile_state or store.musical_profiles.readiness_fingerprint(
        item['key'] for item in readiness['tracks'])
    encoded = json_cache.encode(readiness)
    bundles['_meta'].pop('vibe_readiness', None)
    if len(encoded.encode()) <= vibe_readiness_index.MAX_INDEX_BYTES:
        bundles['_meta']['vibe_readiness'] = encoded
    return bundles


def candidates(store, preset, lane, *, include_genres=(), avoid_genres=()):
    return _stored_pools(store, preset, [lane], include_genres, avoid_genres)[lane]


def live_reserves(store, surface, lanes, include, avoid):
    """Read through holes and prolific artists until each requested reserve is full."""
    from yt_playlist.rec.artist_variety import Selection
    selections = {lane: Selection(8, POOL_LIMIT, limit=POOL_LIMIT) for lane in lanes}
    pending = list(lanes)
    offset = 0
    while pending:
        check_cancellable_work()
        pages = {lane: store.recommendations.repository.vibe_reserve_page(surface, lane, offset, POOL_LIMIT)
                 for lane in pending}
        axes = (store.genres.feature_axes(t['genre'] for page in pages.values() for t in page)
                if include or avoid else {})
        credits = store.artists.track_keys(keys={t['key'] for page in pages.values() for t in page})
        more = []
        for lane, page in pages.items():
            for track in page:
                family = axes.get(track.get('genre'), ('', None))[0]
                if family in avoid or include and family not in include:
                    continue
                track['artist_ids'] = credits.get(track['key'])
                if selections[lane].add(track):
                    break
            else:
                if len(page) == POOL_LIMIT:
                    more.append(lane)
        pending = more
        offset += POOL_LIMIT
    return {lane: selection.finish() for lane, selection in selections.items()}


def _stored_pools(store, preset, lanes, include_genres, avoid_genres, *, ranking_only=False):
    """Share catalog and musical evidence across the requested lanes."""
    if not getattr(store, '_read_only', False):
        with store.read_view() as reader:
            return _stored_pools(reader, preset, lanes, include_genres, avoid_genres, ranking_only=ranking_only)
    surface = 'vibe:' + preset
    reserves = live_reserves(store, surface, lanes, include_genres, avoid_genres)
    wanted = [('', lane, [item['key'] for item in items]) for lane, items in reserves.items()]
    rows = dict(zip(lanes, store.recommendations.selected_candidates(surface, wanted), strict=True))
    keys = {track['key'] for items in rows.values() for track in items}
    fits = store.vibe_predictions.ranking_fits(list(keys), preset) if ranking_only else {}
    profiles = musical_character.load(store, list(keys - fits.keys()))
    profiles.update({key: {'_rank_only': True, 'vibes': {'fits': {preset: fit}}}
                     for key, fit in fits.items()})
    for items in rows.values():
        for track in items:
            track['musical'] = profiles.get(track['key'])
        items.sort(key=lambda track: home_vibe.order_key(track, preset))
    return rows



def eligibility_inputs(store, items, now, *, include_discoveries=True, hydrated=False, check_genres=True):
    """Resolve live exclusions once for a set of already prepared candidates."""
    keys = list(dict.fromkeys(item['key'] for item in items))
    blocked = home_exclusions(store, keys if check_genres else None, now, check_genres=check_genres)
    if hydrated:
        # candidate_pages already resolved current membership and source metadata
        # on this pinned reader. Reuse it rather than querying each owner again.
        owned = {item['key']: item for item in items if not item['_radio_fresh']}
        discoveries = {item['key']: item for item in items if item['_radio_fresh']}
        metadata = {item['key']: item for item in items}
    else:
        def catalog():
            # These projections consume catalog fields, never enrichment's
            # scheduling timestamps. Metadata and membership changes still
            # invalidate the result through their real owner revisions.
            with column_group_reads(store, 'recordings', 'catalog'):
                owned = {key: {**row, 'album': row.get('album') or ''}
                         for key, row in store.rec_query.group_candidates(keys).items()}
                # Fresh lanes always reject an owned recording, and other
                # lanes use its owned entry. Do not hydrate that recording's
                # unused discovery alternative a second time.
                discoveries = (store.discovery.candidate_tracks_by_keys([key for key in keys if key not in owned])
                               if include_discoveries else {})
                sources = store.rec_eligibility.offer_metadata(
                    [item['video_id'] for item in discoveries.values() if item['video_id']])
                metadata = {key: sources.get(row['video_id'], {}) for key, row in discoveries.items()}
                # The owned-entry query already resolved these same catalog
                # fields. Do not resolve its YouTube sources again through catalog_tracks.
                # Key metadata by recording identity: local recordings have no
                # YouTube ID and must never overwrite each other's duration/genre.
                metadata.update({key: {'video_id': row['video_id'], 'genre': row['genre'],
                    'duration': row['duration_s'],
                    'orig_title': row.get('orig_title'), 'artist_browse_id': row.get('artist_browse_id')}
                    for key, row in owned.items()})
            return _Catalog((owned, discoveries, metadata))
        # Catalog fields do not depend on the request clock. A tracked reader
        # can reuse them only while their actual SQL dependencies are unchanged;
        # feedback, expiring exclusions and weights are always resolved below.
        owned, discoveries, metadata = store.memoized_read(
            ('vibe-eligibility-catalog', tuple(keys), include_discoveries), catalog).groups
    weights = store.rec_model.get_weights(now=now)
    maximum = 60 * rec_params.get_param(store, 'max_track_minutes')
    muted = {normalize(artist) for artist in store.rec_model.muted_artists()}
    axes = store.genres.feature_axes([*(item.get('genre') for item in items),
        *(item.get('genre') for item in metadata.values()),
        *(item.get('genre') for item in [*owned.values(), *discoveries.values()])])
    return blocked, owned, discoveries, metadata, weights, maximum, muted, axes


def eligible(store, items, now, lane, excluded=(), *, include_genres=(), avoid_genres=(), inputs=None):
    return list(iter_eligible(store, items, now, lane, excluded,
                             include_genres=include_genres, avoid_genres=avoid_genres, inputs=inputs))


def iter_eligible(store, items, now, lane, excluded=(), *, include_genres=(), avoid_genres=(), inputs=None):
    """Yield live eligible candidates; ordered consumers can stop after filling their menu."""
    if lane == 'comfort':
        from yt_playlist.rec.eligibility import comfort_tracks
        items = comfort_tracks(store, items, now)
    inputs = inputs if inputs is not None else eligibility_inputs(store, items, now, include_discoveries=lane == 'fresh')
    return iter_eligible_values(items, lane, excluded, include_genres=include_genres,
                                avoid_genres=avoid_genres, inputs=inputs)


def iter_eligible_values(items, lane, excluded=(), *, include_genres=(), avoid_genres=(), inputs):
    blocked, owned, discoveries, metadata, weights, maximum, muted, axes = inputs
    blocked = blocked | set(excluded)
    for item in items:
        current = (discoveries if lane == 'fresh' else owned).get(item['key'])
        if (not current or item['key'] in blocked or (lane == 'fresh' and item['key'] in owned)
                or normalize(current.get('artist') or '') in muted):
            continue
        details = metadata.get(item['key'], {})
        genre = details.get('genre') or current.get('genre') or item.get('genre') or ''
        family, subgenre = axes.get(genre, ('', None))
        if (weights.get(f'genre:{family}', 1) == 0
                or weights.get(f'genre:{subgenre}', 1) == 0
                or family in avoid_genres
                or (include_genres and family not in include_genres)
                or (details.get('duration') and details['duration'] > maximum)
                or (item.get('genre') and family != axes[item['genre']][0])):
            continue
        yield {**item, **{key: current[key] for key in ('title', 'artist', 'video_id', 'local_id',
                                                     'recording_id', 'thumbnail', 'artist_ids')
                         if key in current},
               **{key: details[key] for key in ('orig_title', 'artist_browse_id', 'duration') if key in details}}


def diversify(items, artist_cap, album_cap, *, size=12, version_policy=None):
    from yt_playlist.rec.artist_variety import distinct_edits, select
    return select(distinct_edits(items), artist_cap, album_cap, limit=size, minimum=size, version_policy=version_policy)


def pick(store, now, preset, lane, excluded=(), *, size=12,
         include_genres=(), avoid_genres=(), version_policy=None):
    filters = {'include_genres': include_genres, 'avoid_genres': avoid_genres}
    items = _stored_pools(store, preset, [lane], include_genres, avoid_genres, ranking_only=True)[lane]
    pool = eligible(store, items, now, lane.split(':')[0], excluded, **filters)
    # Explicit genre restrictions apply before fit; automatic style heads do not.
    pool.sort(key=lambda item: home_vibe.order_key(item, preset))
    tracks = diversify(pool, int(rec_params.get_param(store, 'modes_artist_cap')),
                       int(rec_params.get_param(store, 'modes_album_cap')), size=size, version_policy=version_policy)
    return _restore_selected_profiles(store, tracks)


def _restore_selected_profiles(store, tracks):
    keys = {track['key'] for track in tracks if (track.get('musical') or {}).get('_rank_only')}
    if keys:
        profiles = musical_character.load(store, sorted(keys))
        for track in tracks:
            if track['key'] in keys:
                track['musical'] = profiles.get(track['key'])
    return tracks


def card_metadata(store, preset):
    surface = 'vibe:' + preset
    meta = store.recommendations.pool('home', 'all', 'explore') or {}
    comfort = store.recommendations.pool(surface, '', 'comfort')
    count = comfort['eligible_count'] if comfort else 0
    cuts = [meta['year_low'], meta['year_high']] if meta.get('year_low') is not None else None
    return {'comfort_pool': count or 0, 'year_cuts': cuts}


def assemble(store, now, preset, epoch=0, *, include_genres=(), avoid_genres=(), version_policy=None):
    if not getattr(store, '_read_only', False):
        with store.read_view() as reader:
            return assemble(reader, now, preset, epoch, include_genres=include_genres, avoid_genres=avoid_genres,
                            version_policy=version_policy)
    meta = card_metadata(store, preset)
    lanes = list(_LABELS)
    if meta.get('year_cuts'):
        lanes.append(f'temporal:{epoch % 3}')
    selected = _stored_pools(store, preset, lanes, include_genres, avoid_genres, ranking_only=True)
    inputs = eligibility_inputs(store, [item for pool in selected.values() for item in pool], now, hydrated=True)
    artist_cap = int(rec_params.get_param(store, 'modes_artist_cap'))
    album_cap = int(rec_params.get_param(store, 'modes_album_cap'))
    shortened = set()

    def select(lane, seen):
        pool = eligible(store, selected[lane], now, lane.split(':')[0], seen,
                        include_genres=include_genres, avoid_genres=avoid_genres, inputs=inputs)
        pool.sort(key=lambda item: home_vibe.order_key(item, preset))
        tracks = diversify(pool, artist_cap, album_cap, version_policy=version_policy)
        if len(tracks) < 12 and (version_policy or {}).get('confirmed_memberships'):
            chosen = {track['key'] for track in tracks}
            versions = VersionSelection(version_policy, existing=chosen)
            if any(track['key'] not in chosen and not versions.permits(track['key']) for track in pool):
                shortened.add(lane)
        return tracks
    cards = assemble_lanes(meta, epoch, rec_params.get_param(store, 'comfort_min_pool'), select)
    for card in cards:
        if card['pool_lane'] in shortened:
            card['version_notice'] = 'Additional versions were left out of this mix.'
    return _finish_cards(store, preset, cards)


def _finish_cards(store, preset, cards):
    profiles = musical_character.load(store, list(dict.fromkeys(item['key'] for card in cards for item in card['tracks']
        if (item.get('musical') or {}).get('_rank_only'))))
    for card in cards:
        lane = card.pop('pool_lane')
        card['tracks'] = [{**item, 'musical': profiles[item['key']]} if item['key'] in profiles else item
                          for item in card['tracks']]
        card['tracks'] = [{**item, 'serving_context': {**item.get('serving_context', {}),
            'ordering_ranker': home_vibe.VERSION, 'source_ranker': lane, 'vibe': preset,
            'vibe_affinity': home_vibe.affinity(item, preset), 'taste_score': home_vibe.taste_score(item),
            **musical_character.provenance(item)}} for item in card['tracks']]
    return cards


def assemble_lanes(meta, epoch, comfort_minimum, select):
    """Shared lane/fallback selection for serving and the compact readiness view."""
    lanes = dict(_LABELS)
    if meta.get('comfort_pool', 0) < comfort_minimum:
        del lanes['comfort']
        if meta.get('year_cuts'):
            lanes[f'temporal:{epoch % 3}'] = ('Throwback', 'Time Flies', 'Recent Picks')[epoch % 3]
    cards, seen = [], set()
    for lane, label in lanes.items():
        tracks = select(lane, seen)
        if lane == 'comfort' and len(tracks) < 4 and meta.get('year_cuts'):
            lane = f'temporal:{epoch % 3}'
            label = ('Throwback', 'Time Flies', 'Recent Picks')[epoch % 3]
            tracks = select(lane, seen)
        if len(tracks) < 4:
            continue
        cards.append({'lane': lane.split(':')[0], 'label': label, 'mode_id': None,
                      'ranker': home_vibe.VERSION, 'pool_lane': lane, 'tracks': tracks})
        seen.update(item['key'] for item in tracks)
    return cards
