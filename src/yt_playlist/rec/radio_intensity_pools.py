"""Intensity-steered pool assembly, caching, and selection tiers for On Air."""
from contextlib import nullcontext

from yt_playlist.rec import radio_catalog, radio_intensity, radio_rotation, radio_tuned
from yt_playlist.rec.radio_identity import excluded as track_excluded
from yt_playlist.rec.radio_ranking import GENRE_POOL_LIMIT
from yt_playlist.rec.stored_radio import LOOKAHEAD as CLUSTER_POOL_LIMIT


def fresh_reserve(candidates, excluded, used, genres):
    """Supplement owned leaves with ranked, currently eligible discoveries."""
    allowed = lambda track: candidates._allowed(track) and (genres is None or genres.allows(track))
    fresh = candidates.shared_fresh
    if fresh is None:
        fresh = candidates.prepared.planning_fact('shared-fresh', lambda: candidates.prepared.tracks(
            candidates.prepared.fresh_surface, 'all', 'fresh', allowed=candidates._allowed))
    tracks = [dict(track) for track in fresh if track['key'] not in used
              and not track_excluded(track, excluded) and allowed(track)]
    candidates._rotation_facts(tracks)
    tracks = [track for track in tracks if track['_radio_rotation'] == 'new']
    if len(tracks) < CLUSTER_POOL_LIMIT // 2:
        used = used | {track['key'] for track in tracks}
        genre = genres.key(genres.current) if genres and genres.pinned else None

        def load():
            return candidates.prepared.tracks(
                candidates.prepared.fresh_surface, 'all', 'fresh',
                excluded=excluded, used=used, allowed=allowed, limit=CLUSTER_POOL_LIMIT - len(tracks),
                unheard_discoveries=True)

        key = ('fresh-reserve', genre, frozenset(excluded), frozenset(used))
        tracks += candidates.prepared.planning_fact(key, load)
    return [{**track, '_radio_fresh': True, '_radio_catalog_score': 1 - i / CLUSTER_POOL_LIMIT}
            for i, track in enumerate(tracks)]


def rotation_group_tracks(candidates, eligible, history, order, *, prefetched=False):
    """Prefer tracks from a nearby group supplying the due category within the same fit tier."""
    if not prefetched:
        candidates._rotation_facts([*eligible, *history[-radio_rotation.WINDOW:]])
    wanted = radio_rotation.next_kind(history, candidates.tuning['comfort'])
    source = [track for track in eligible if track['_radio_rotation'] == wanted] or eligible
    mid = min((candidates.cluster_for(track) for track in source), key=order.index)
    return [track for track in eligible if candidates.cluster_for(track) == mid]


def ordered_track_groups(candidates, current, *, neighbour_count):
    """Themed starts inside its current leaf; its genre pin governs fallback."""
    others = [mid for mid in candidates.pools if mid != current]
    nearby = candidates.tuning['theme'] >= .5
    others.sort(key=lambda mid: candidates._track_group_priority(current, mid, nearby))
    if candidates.tuning['theme'] == 1:
        return [current, *others]
    if candidates.tuning['theme'] > 0:
        others = others[:neighbour_count]
        # Intermediate settings progressively change the chance of leaving
        # the current region, rather than exhausting it at every dial value.
        return ([current, *others] if candidates.rng.random() < candidates.tuning['theme']
                else [*others, current])
    return [*others, current]


def intensity_group_order(candidates, current, genres, excluded):
    if candidates._tuning_read and candidates.prepared.has_intensity:
        return candidates._ordered_track_groups(current)
    if (genres.breadth == 1 and candidates.group_head
            or not candidates.cluster_members and (genres.pinned or genres.breadth == 1)):
        return candidates._genre_modes(genres, excluded)
    return candidates._ordered_track_groups(current)


def intensity_candidates(candidates, history, excluded, genres, group_order, preference, *, reserved=()):
    """Compare prepared fit across track groups before hydrating at most four pools."""
    if (candidates.cluster_members and preference.share < radio_intensity.NEUTRAL
            and callable(getattr(candidates.prepared, 'tuning_ranks', None))):
        # Persisted max(Energize,Release) headings cannot bound Relax or
        # confidence. Rank the current light SQL rows before hydrating the
        # shortlist, just as the shared live fill does.
        with candidates.prepared.planning_read():
            candidates.refresh_exclusions()
            rows = radio_tuned.tuned_group_shortlist(candidates, history, excluded, genres, group_order, preference)
            if rows is not None:
                used = {track['key'] for track in history} | candidates.blocked
                return candidates._selection_tier(rows, history, excluded, genres, used,
                                                  group_order, preference, reserved)
    if candidates.prepared.has_intensity:
        with candidates.prepared.planning_read():
            return candidates._stored_intensity_candidates(history, excluded, genres, group_order, preference,
                                                           reserved=reserved)
    candidates.refresh_exclusions()
    candidates.genre_weights = candidates.read_store.rec_model.get_weights(
        now=max(candidates.prepared_at, candidates.now_sampled_at))
    used = {t['key'] for t in history} | candidates.blocked
    used.update(candidates.by_video[v]['key'] for v in excluded if v in candidates.by_video)
    order = list(dict.fromkeys([*group_order, *candidates.pools]))
    if candidates._scoped_axes and candidates._has_genre_exclusions():
        labels = [{'genre': label} for mid in order for bands in (candidates.intensity_index.get(mid),) if bands
                  for _, group_labels in radio_intensity.ordered_bands(bands, preference)
                  for label in group_labels]
        if labels:
            reader = candidates.read_store
            with (candidates.inputs.read_view() if reader is candidates.store else nullcontext(reader)) as reader:
                candidates._page_axes(reader, labels)
    options = []
    for rank, mid in enumerate(order):
        bands = candidates.intensity_index.get(mid)
        if bands:
            for priority, labels in radio_intensity.ordered_bands(bands, preference):
                if any(candidates._genre_allowed(label) and genres.allows({'genre': label})
                       and any(key not in used for key in keys) for label, keys in labels.items()):
                    options.append((priority, rank, mid))
                    break
        else:
            rows = [t for t in candidates._initial_track_group_pool(mid)
                    if t['key'] not in used and not track_excluded(t, excluded)
                    and candidates._allowed(t) and genres.allows(t)]
            if rows:
                priority = min(radio_intensity.track_priority(t, preference) for t in rows)
                options.append((priority, rank, mid))
            elif candidates.cluster_members.get(mid):
                options.append((radio_intensity.priority(radio_intensity.NEUTRAL, preference),
                                rank, mid))
    eligible = []
    for _, _, mid in sorted(options)[:GENRE_POOL_LIMIT]:
        bands = candidates.intensity_index.get(mid)
        if bands:
            token = (mid, preference)
            pool = [t for t in candidates.intensity_pools.get(token, []) if t['key'] not in used
                    and not track_excluded(t, excluded) and candidates._allowed(t) and genres.allows(t)]
            if len(pool) < 24:
                keys = (key for _, labels in radio_intensity.ordered_bands(bands, preference)
                        for label, members in labels.items() if candidates._genre_allowed(label)
                        and genres.allows({'genre': label}) for key in members)
                pool = radio_catalog.cluster_pool(
                    candidates.read_store, keys, excluded, used,
                    lambda t: candidates._allowed(t) and genres.allows(t), limit=CLUSTER_POOL_LIMIT)
                for track in pool:
                    track['_radio_mode'] = mid
                    candidates.membership[track['key']] = mid
                candidates.retain(pool)
                candidates._read_vectors([t['key'] for t in pool])
                candidates._cache_intensity_pool(token, pool)
        else:
            pool = (candidates._cluster_pool(mid, history, excluded, genres=genres)
                    if candidates.cluster_members else candidates._load(mid))
        eligible += [t for t in pool if not track_excluded(t, excluded) and t['key'] not in used
                     and candidates._allowed(t) and genres.allows(t)]
    return candidates._selection_tier(eligible, history, excluded, genres, used, order, preference, reserved)


def stored_intensity_candidates(candidates, history, excluded, genres, group_order, preference, *,
                                heads=False, reserved=()):
    def eligibility():
        candidates.refresh_exclusions()
        return candidates.read_store.rec_model.get_weights(
            now=max(candidates.prepared_at, candidates.now_sampled_at))

    candidates.genre_weights = candidates.prepared.planning_fact('radio-genre-weights', eligibility)
    used = {t['key'] for t in history} | candidates.blocked
    used.update(candidates.by_video[video]['key'] for video in excluded if video in candidates.by_video)
    order = list(dict.fromkeys([*group_order, *candidates.pools]))
    if candidates._tuning_read and (genres.pinned or genres.breadth or genres.focus or candidates._has_genre_exclusions()):
        headings = candidates.prepared.intensity_headings()
        candidates._page_axes(candidates.read_store, ({'genre': label} for bands in headings.values()
                                                     for labels in bands.values() for label in labels))
    allowed = lambda track: candidates._allowed(track) and genres.allows(track)
    genre_matches = {}

    def genre_allowed(label):
        if label not in genre_matches:
            genre_matches[label] = candidates._genre_allowed(label) and genres.allows({'genre': label})
        return genre_matches[label]

    criteria = dict(allowed=allowed, genre_allowed=genre_allowed, excluded=excluded, used=used)
    eclectic = candidates.group_head and genres.breadth == 1
    options = radio_intensity.rank_prepared_track_groups(
        candidates.prepared, order, preference, criteria, limit=GENRE_POOL_LIMIT, eclectic=eclectic,
        contrast=genres.contrast if genres.recent else None)
    eligible = []
    for _, _, mid, witness in options:
        if not candidates._tuning_read:
            candidates._initial_track_group_pool(mid)
        token = (mid, preference)
        pool = [track for track in candidates.intensity_pools.get(token, []) if track['key'] not in used
                and not track_excluded(track, excluded) and allowed(track)]
        if len(pool) < 24:
            _, pool = candidates.prepared.intensity_pool(mid, preference, **criteria,
                                                        limit=16 if heads else CLUSTER_POOL_LIMIT)
            if not pool:
                pool = candidates.prepared.tracks('radio', mid, 'membership', allowed=allowed, excluded=excluded,
                                                  used=used, include_display=False, prepare_page=candidates._page_axes,
                                                  limit=16 if heads else CLUSTER_POOL_LIMIT)
            for track in pool:
                track['_radio_mode'] = mid
                candidates.membership[track['key']] = mid
            candidates.retain(pool)
            candidates._read_vectors([track['key'] for track in pool])
            candidates._cache_intensity_pool(token, pool)
        if eclectic:
            # A rotating lookahead can miss the recording used to admit this leaf.
            witness['_radio_mode'] = mid
            candidates.membership[witness['key']] = mid
            candidates.retain([witness])
            pool = [witness, *(track for track in pool if track['key'] != witness['key'])][:CLUSTER_POOL_LIMIT]
        eligible.extend(pool)
    if heads:
        wanted = radio_rotation.next_kind(history, candidates.tuning['comfort'])
        if wanted == 'new' and not any(track['_radio_rotation'] == wanted for track in eligible):
            fresh = candidates._fresh_reserve(excluded, used | {track['key'] for track in eligible}, genres)
            candidates.retain(fresh)
            candidates._read_vectors([track['key'] for track in fresh])
            eligible.extend(fresh)
        return eligible
    return candidates._selection_tier(eligible, history, excluded, genres, used, order, preference, reserved)


def cache_intensity_pool(candidates, token, pool):
    # A softer slot depends on its preceding song. Retain only the current
    # shortlists, rather than one full pool for every song heard all day.
    candidates.intensity_pools[token] = pool
    while len(candidates.intensity_pools) > GENRE_POOL_LIMIT * 2:
        candidates.intensity_pools.pop(next(iter(candidates.intensity_pools)))


def selection_tier(candidates, eligible, history, excluded, genres, used, order, preference, reserved):
    wanted = radio_rotation.next_kind(history, candidates.tuning['comfort'])
    if candidates.group_head and (wanted == 'new' or not eligible):
        fresh = candidates._fresh_reserve(excluded, used | {track['key'] for track in eligible}, genres)
        candidates.retain(fresh)
        eligible.extend(fresh)
    eligible = radio_intensity.narrow(eligible, preference)
    if reserved:
        eligible = [track for track in eligible if not track_excluded(track, reserved)] or eligible
    # Eclectic compares contrast across groups in the selected energy tier.
    if candidates.cluster_members and eligible and not (candidates.group_head and genres.breadth == 1):
        return candidates._rotation_group_tracks(eligible, history, order)
    return eligible
