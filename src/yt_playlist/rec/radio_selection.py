"""Choose a successor or stream anchor, widening the search only when needed."""
import math

from yt_playlist.rec import radio_intensity, radio_ranking, radio_rotation, radio_tuned
from yt_playlist.rec.radio_genres import GenrePolicy
from yt_playlist.rec.radio_identity import excluded as track_excluded
from yt_playlist.rec.radio_ranking import GENRE_POOL_LIMIT
from yt_playlist.rec.stored_radio import LOOKAHEAD as CLUSTER_POOL_LIMIT


def _bounded_track_groups(groups, current):
    """Keep the preferred order with room for the current group as a fallback."""
    bounded = groups[:GENRE_POOL_LIMIT]
    if current not in bounded and current in groups:
        bounded[-1] = current
    return bounded


def _genre_pick(model, history, target, feedback, genres, excluded, *, sequence=False):
    model.refresh_exclusions()
    modes = model._genre_modes(genres, excluded)[:GENRE_POOL_LIMIT]
    eligible = [t for mid in modes for t in model._load(mid) if not track_excluded(t, excluded)]
    pick = radio_ranking.choose(model, eligible, history, target, feedback, genres, sequence=sequence)
    if pick is not None or not genres.pinned:
        return pick
    return _catalog_pick(model, history, target, feedback, genres, excluded, sequence=sequence)


def _catalog_pick(model, history, target, feedback, genres, excluded, *, other_anchors=(), sequence=False,
                  preference=None, fresh_only=False):
    # Preserve the exact genre when prepared lookahead is exhausted.
    label = genres.key(genres.current)
    if not label:
        return None
    used = {t["key"] for t in history}
    used.update(model.by_video[v]["key"] for v in excluded if v in model.by_video)
    eligible = model._themed_pool(label, genres, excluded, used)
    if fresh_only:
        eligible = [track for track in eligible if track.get('_radio_fresh')]
    return radio_ranking.choose(model, eligible, history, target, feedback, genres,
                                other_anchors=other_anchors, sequence=sequence, preference=preference)


def _group_pick(model, current, history, target, feedback, genres, excluded, *,
                other_anchors=(), sequence=False, anchor_track=None):
    modes = model._ordered_track_groups(current)
    if model.group_head and genres.breadth == 1:
        model.refresh_exclusions()
        if not (model._tuning_read and model.prepared.has_intensity):
            modes = list(dict.fromkeys([*model._genre_modes(genres, excluded), current, *modes]))
        if model.prepared.has_intensity:
            with model.prepared.planning_read():
                eligible = model._stored_intensity_candidates(history, excluded, genres, modes, None)
            pick = radio_ranking.choose(model, eligible, history, target, feedback, genres,
                                other_anchors=other_anchors, sequence=sequence)
        else:
            eligible, non_empty = [], 0
            for mid in dict.fromkeys([*modes, *model.pools]):
                pool = model._cluster_pool(mid, history, excluded, genres=genres)
                if not pool:
                    continue
                eligible.extend(pool)
                non_empty += 1
                if non_empty >= GENRE_POOL_LIMIT:
                    break
            used = {track['key'] for track in [*history, *eligible]}
            used.update(model.by_video[video]['key'] for video in excluded if video in model.by_video)
            eligible = model._selection_tier(eligible, history, excluded, genres, used, modes,
                                            preference=None, reserved=())
            pick = radio_ranking.choose(model, eligible, history, target, feedback, genres,
                                other_anchors=other_anchors, sequence=sequence)
        if pick is not None:
            return pick
        pool = model._live_group_pool(None, history, excluded, genres=genres)
        if pool:
            pick = radio_ranking.choose(model, pool, history, target, feedback, genres,
                                other_anchors=other_anchors, sequence=sequence)
            if pick is not None:
                return pick
        used = {track['key'] for track in history}
        used.update(model.by_video[video]['key'] for video in excluded if video in model.by_video)
        pool = model._fallback_catalog_pool(excluded, used, genres)
        if pool:
            return radio_ranking.choose(model, pool, history, target, feedback, genres,
                                other_anchors=other_anchors, sequence=sequence)
        return None
    if genres.pinned:
        genre = genres.key(genres.current)
        modes[1:] = sorted(modes[1:], key=lambda mid: not any(
            model.axes.get(label, (None, None))[1] == genre
            for label, _ in model.modes.get(mid, {}).get('genres', ())))
    elif other_anchors:
        taken = {model.cluster_for(track) for track in other_anchors}
        modes.sort(key=lambda mid: mid in taken)
    model._read_vectors([track['key'] for track in other_anchors])
    wanted = radio_rotation.next_kind(history, model.tuning['comfort'])
    fallback, fallback_gap = None, 0
    tried = set()
    current_empty = False

    def consider(eligible):
        nonlocal fallback, fallback_gap
        if not eligible:
            return None
        pick = radio_ranking.choose(model, eligible, history, target, feedback, genres, other_anchors=other_anchors,
                            sequence=sequence)
        if pick is None:
            return None
        gap = radio_rotation.artist_gap(pick, history)
        rotation_matches = pick['_radio_rotation'] == wanted or (genres.pinned and wanted != 'new')
        if gap > radio_rotation.ARTIST_GAP and rotation_matches:
            return pick
        if gap > fallback_gap:
            fallback, fallback_gap = pick, gap
        return None

    for mid in _bounded_track_groups(modes, current):
        tried.add(mid)
        eligible = model._cluster_pool(mid, history, excluded, genres=genres)
        if not eligible:
            if mid == current:
                current_empty = True
            continue
        pick = consider(eligible)
        if pick is not None:
            return pick

    if fallback is None:
        widening = []
        if current_empty and anchor_track is not None:
            moved = model._live_group(anchor_track)
            if moved and moved not in tried:
                if moved in model.pools:
                    model.membership[anchor_track['key']] = moved
                    widening.extend(mid for mid in (moved, *model._neighbours(moved)) if mid not in tried)
                else:
                    pick = consider(model._live_group_pool(moved, history, excluded, genres=genres))
                    if pick is not None:
                        return pick
        if fallback is None:
            nearby = model.tuning['theme'] >= .5
            rest = [mid for mid in model.pools if mid not in tried and mid not in widening]
            rest.sort(key=lambda mid: model._track_group_priority(current, mid, nearby))
            if genres.pinned:
                genre = genres.key(genres.current)
                rest.sort(key=lambda mid: not any(
                    model.axes.get(label, (None, None))[1] == genre
                    for label, _ in model.modes.get(mid, {}).get('genres', ())))
            elif other_anchors:
                taken = {model.cluster_for(track) for track in other_anchors}
                rest.sort(key=lambda mid: mid in taken)
            non_empty = 0
            for mid in dict.fromkeys([*widening, *rest]):
                tried.add(mid)
                eligible = model._cluster_pool(mid, history, excluded, genres=genres)
                if not eligible:
                    continue
                non_empty += 1
                pick = consider(eligible)
                if pick is not None:
                    return pick
                if non_empty >= GENRE_POOL_LIMIT:
                    break

    if model.group_head and (wanted == 'new' or fallback is None):
        used = {track['key'] for track in history}
        used.update(model.by_video[video]['key'] for video in excluded if video in model.by_video)
        fresh = model._fresh_reserve(excluded, used, genres)
        model.retain(fresh)
        pick = radio_ranking.choose(model, fresh, history, target, feedback, genres, other_anchors=other_anchors,
                            sequence=sequence)
        if pick and radio_rotation.artist_gap(pick, history) >= fallback_gap:
            return pick
        if genres.pinned and wanted == 'new':
            # A matching Discovery recording can arrive after the Fresh
            # rank was prepared. Query the bounded themed catalog before
            # falling back to an owned group track.
            pick = _catalog_pick(model, history, target, feedback, genres, excluded,
                                      other_anchors=other_anchors, sequence=sequence,
                                      fresh_only=True)
            if pick is not None:
                return pick
    if fallback is None and genres.pinned:
        return _catalog_pick(model, history, target, feedback, genres, excluded,
                                  other_anchors=other_anchors, sequence=sequence)
    if fallback is None and not genres.pinned:
        pool = model._live_group_pool(None, history, excluded, genres=genres)
        if pool:
            pick = radio_ranking.choose(model, pool, history, target, feedback, genres, other_anchors=other_anchors,
                                sequence=sequence)
            if pick is not None:
                return pick
        used = {track['key'] for track in history}
        used.update(model.by_video[video]['key'] for video in excluded if video in model.by_video)
        pool = model._fallback_catalog_pool(excluded, used, genres)
        if pool:
            return radio_ranking.choose(model, pool, history, target, feedback, genres, other_anchors=other_anchors,
                                sequence=sequence)
    return fallback


def primary_direction_anchor(model, history, other_anchors, *, excluded, feedback, mix_position):
    if (mix_position is not None and model.lazy_modes and model.cluster_members):
        excluded = set(excluded) | {t['key'] for t in [*history, *other_anchors]}
        return radio_tuned.live_energy_pick(model, history, None, feedback, excluded, history[-1] if history else None,
                                      mix_position, (), other_anchors=other_anchors)
    preference = radio_intensity.preference(model.tuning['energy'], mix_position, history[-1] if history else None,
                                            rng=model.rng)
    if preference is not None:
        excluded = set(excluded) | {t['key'] for t in [*history, *other_anchors]}
        current = model._context(history)
        genres = GenrePolicy(model.tuning['theme'], history + other_anchors,
                             current=history[-1] if history else None, axes=model.axes)
        groups = model._intensity_group_order(current, genres, excluded)
        taken = {model.cluster_for(track) for track in other_anchors}
        if model.tuning['theme'] < 1:
            groups.sort(key=lambda mid: mid in taken)
        eligible = model._intensity_candidates(history, excluded, genres, groups, preference)
        pick = radio_ranking.choose(model, eligible, history, None, feedback, genres, preference=preference)
        if pick is None and genres.pinned:
            return _catalog_pick(model, history, None, feedback, genres, excluded, other_anchors=other_anchors,
                                      preference=preference)
        return pick
    if model.cluster_members:
        excluded = set(excluded) | {t['key'] for t in [*history, *other_anchors]}
        current = (model.cluster_for(history[-1]) if model.tuning['theme'] == 1 and history
                   else model._context(history))
        genres = GenrePolicy(model.tuning['theme'], history, axes=model.axes)
        return _group_pick(model, current, history, None, feedback, genres, excluded, other_anchors=other_anchors,
                                anchor_track=history[-1] if history else None)
    genres = GenrePolicy(model.tuning["theme"], history + other_anchors,
                         current=history[-1] if history else None, axes=model.axes)
    excluded = set(excluded) | {t["key"] for t in [*history, *other_anchors]}
    if genres.pinned or genres.breadth == 1:
        return _genre_pick(model, history, None, feedback, genres, excluded)
    current = model._context(history)
    taken = {model.cluster_for(t) for t in other_anchors}
    # Apply the categorical preference before shortlisting nearby track groups.
    neighbours = sorted(model._neighbours(current), key=lambda mid: model._now(mid), reverse=True)
    # Alternatives take distinct local edges, without a farthest-song search.
    destinations = [mid for mid in neighbours if mid not in taken]
    if not destinations:
        destinations = [mid for mid in [current, *neighbours] if mid not in taken]
    if not destinations:
        destinations = [current, *neighbours]
    # Prefer distinct track groups while avoiding a repeat of an artist that just played.
    destinations += [mid for mid in [current, *neighbours] if mid not in destinations]
    eligible, checked = [], set()
    target = history[-1] if history and model.tuning["theme"] > .8 else None
    for mid in _bounded_track_groups(destinations, current):
        checked.add(mid)
        eligible += [t for t in model._load(mid) if not track_excluded(t, excluded)]
        if any(radio_rotation.artist_gap(t, history) > radio_rotation.ARTIST_GAP
               and model.fits(t, target) for t in eligible):
            break
    pick = radio_ranking.choose(model, eligible, history, target, feedback, genres)
    if pick is not None:
        return pick
    non_empty = 0
    widened = []
    for mid in model.pools:
        if mid in checked:
            continue
        found = [t for t in model._load(mid) if not track_excluded(t, excluded)]
        if not found:
            continue
        widened.extend(found)
        non_empty += 1
        if non_empty >= GENRE_POOL_LIMIT:
            break
    return radio_ranking.choose(model, widened, history, target, feedback, genres)


def _collect_unplayed_candidates(model, history, excluded, *, current=None, genres=None,
                                 family=None, require_intensity=True, nearest_intensity=False,
                                 other_anchors=()):
    model.refresh_exclusions()
    used = {t['key'] for t in history} | model.blocked
    used.update(model.by_video[v]['key'] for v in excluded if v in model.by_video)
    if family is not None:
        model._load_taxonomy()

    def matches(track):
        if track['key'] in used or track_excluded(track, excluded) or not model._allowed(track):
            return False
        if genres is not None and not genres.allows(track):
            return False
        if family is not None and model.axes.get(track.get('genre'), (None, None))[0] != family:
            return False
        if require_intensity and not model.in_intensity_range(track):
            return False
        return True

    anchor = current or (history[-1] if history else None)
    context = model.cluster_for(anchor) if anchor and model.pools else next(iter(model.pools), None)
    nearby = model.tuning['theme'] >= .5
    order = [mid for mid in model.pools]
    if context in model.pools:
        order.sort(key=lambda mid: (mid != context, model._track_group_priority(context, mid, nearby)))
    if nearest_intensity and model.prepared.has_intensity:
        share = model.tuning['energy']
        headings = model.prepared.intensity_headings()

        def group_band_distance(mid):
            bands = headings.get(mid, {})
            best = min((abs(band / radio_intensity.RESOLUTION - share)
                        for band, labels in bands.items()
                        if any(model._genre_allowed(label)
                               and (genres is None or genres.allows({'genre': label}))
                               and (family is None or model.axes.get(label, (None, None))[0] == family)
                               for label in labels)),
                       default=math.inf)
            return best

        order.sort(key=group_band_distance)
    if family is not None:
        order.sort(key=lambda mid: not any(
            label == family for label, _ in model.modes.get(mid, {}).get('families', ())))
    if genres is not None and genres.pinned:
        genre = genres.key(genres.current)
        order.sort(key=lambda mid: not any(
            model.axes.get(label, (None, None))[1] == genre
            for label, _ in model.modes.get(mid, {}).get('genres', ())))
    elif other_anchors:
        taken = {model.cluster_for(track) for track in other_anchors}
        order.sort(key=lambda mid: mid in taken)

    eligible, seen, non_empty = [], set(), 0
    per_pool = max(1, CLUSTER_POOL_LIMIT // GENRE_POOL_LIMIT)
    for mid in order:
        raw = (model._cluster_pool(mid, history, excluded, genres=genres)
               if model.cluster_members else model._load(mid))
        found = [t for t in raw if t['key'] not in seen and matches(t)]
        if not found:
            continue
        non_empty += 1
        for track in found[:per_pool]:
            seen.add(track['key'])
            eligible.append(track)
        if non_empty >= GENRE_POOL_LIMIT or len(eligible) >= CLUSTER_POOL_LIMIT:
            break
    if not eligible and model.group_head:
        fresh = [t for t in model._fresh_reserve(excluded, used, genres) if t['key'] not in seen and matches(t)]
        if fresh:
            model.retain(fresh)
            eligible.extend(fresh[:CLUSTER_POOL_LIMIT])
            seen.update(t['key'] for t in fresh[:CLUSTER_POOL_LIMIT])
    if not eligible:
        live = [t for t in model._live_group_pool(None, history, excluded, genres=genres)
                if t['key'] not in seen and matches(t)]
        if live:
            eligible.extend(live[:CLUSTER_POOL_LIMIT])
            seen.update(t['key'] for t in live[:CLUSTER_POOL_LIMIT])
    if not eligible:
        fallback = [t for t in model._fallback_catalog_pool(excluded, used, genres)
                    if t['key'] not in seen and matches(t)]
        if fallback:
            eligible.extend(fallback[:CLUSTER_POOL_LIMIT])
    return eligible[:CLUSTER_POOL_LIMIT]


def _nearest_intensity_pick(model, eligible, history, target, feedback, genres, *,
                            other_anchors=(), sequence=False):
    if not eligible:
        return None
    share = model.tuning['energy']

    def distance(track):
        value = radio_intensity.evidence(track)
        if value is None:
            calm = radio_intensity.chill_evidence(track)
            if calm is not None and share < radio_intensity.NEUTRAL:
                return (0, abs((1 - calm) - share))
            return (1, abs(radio_intensity.NEUTRAL - share))
        return (0, abs(value - share))

    ranked = [(distance(track), track) for track in eligible]
    best_tier, best_dist = min(key for key, _ in ranked)
    band = [track for (tier, dist), track in ranked if tier == best_tier and dist <= best_dist + .05]
    return radio_ranking.choose(model, band, history, target, feedback, genres, other_anchors=other_anchors,
                        sequence=sequence, allow_any_intensity=True)


def _replay_pick(model, history, hard_excluded, *, current=None, other_anchors=(), replay_history=None):
    """Replay the oldest played eligible track when no unplayed allowed tracks remain."""
    source = history if replay_history is None else replay_history
    if not source:
        return None
    model.refresh_exclusions()
    latest = {}
    for index, track in enumerate(source):
        latest[track['key']] = (index, track)
    ordered = [track for _, track in sorted(latest.values(), key=lambda item: item[0])]
    blocked = set(hard_excluded)
    if history:
        blocked.add(history[-1]['key'])
    if current is not None:
        blocked.add(current['key'])
    eligible = [track for track in ordered
                if not track.get('unplayed')
                and not track_excluded(track, blocked)
                and model._allowed(track)]
    if not eligible:
        return None
    preferred = eligible
    if other_anchors:
        taken = {track['key'] for track in other_anchors}
        distinct = [track for track in preferred if track['key'] not in taken]
        if distinct:
            preferred = distinct
    chosen = dict(preferred[0])
    chosen['_radio_replay'] = True
    observed = current or history[-1]
    if model.tuning['theme'] == 1:
        genres = GenrePolicy(1, history, current=observed, axes=model.axes)
        if not genres.allows(chosen):
            chosen['_radio_relaxed_genre'] = genres.key(observed) or True
    if not model.in_intensity_range(chosen):
        chosen['_radio_relaxed_intensity'] = round(model.tuning['energy'], 4)
    return chosen


def relaxed_pick(model, history, *, excluded, hard_excluded, target, feedback, current,
                  mix_position, other_anchors=(), sequence=False, replay_history=None):
    """Progressively relax genre pin, then intensity range, then replay oldest played."""
    observed = current or (history[-1] if history else None)
    pinned = model.tuning['theme'] == 1
    pinned_token = (GenrePolicy(1, history, current=observed, axes=model.axes).key(observed) or True) if pinned else None
    intensity_active = model.tuning['energy'] != radio_intensity.NEUTRAL or mix_position is not None
    energy_token = round(model.tuning['energy'], 4)
    preference = radio_intensity.preference(model.tuning['energy'], mix_position, history[-1] if history else None,
                                            rng=model.rng)
    relaxed_genres = GenrePolicy(.5, history, current=observed, axes=model.axes)

    # 1. Relax exact genre pin (same genre family first, then any genre) while keeping intensity.
    if pinned:
        family = model.axes.get((observed or {}).get('genre'), (None, None))[0]
        if family:
            pool = _collect_unplayed_candidates(model, history, excluded, current=observed,
                                                     family=family, require_intensity=True,
                                                     other_anchors=other_anchors)
            pick = radio_ranking.choose(model, pool, history, target, feedback, relaxed_genres,
                                other_anchors=other_anchors, sequence=sequence, preference=preference)
            if pick is not None:
                return {**pick, '_radio_relaxed_genre': pinned_token}
        if preference is not None:
            context = (model.cluster_for(target or observed)
                       if (target or observed) and model.pools else next(iter(model.pools), None))
            groups = model._ordered_track_groups(context) if context in model.pools else list(model.pools)
            if other_anchors:
                taken = {model.cluster_for(track) for track in other_anchors}
                groups.sort(key=lambda mid: mid in taken)
            eligible = model._intensity_candidates(history, excluded, relaxed_genres, groups, preference)
            pick = radio_ranking.choose(model, eligible, history, target, feedback, relaxed_genres,
                                other_anchors=other_anchors, sequence=sequence, preference=preference)
            if pick is not None:
                return {**pick, '_radio_relaxed_genre': pinned_token}
        pool = _collect_unplayed_candidates(model, history, excluded, current=observed,
                                                 require_intensity=True, other_anchors=other_anchors)
        pick = radio_ranking.choose(model, pool, history, target, feedback, relaxed_genres,
                            other_anchors=other_anchors, sequence=sequence, preference=preference)
        if pick is not None:
            return {**pick, '_radio_relaxed_genre': pinned_token}

    # 2. Relax intensity range to nearest intensity (trying pinned genre, then family, then any genre).
    if intensity_active:
        attempts = []
        if pinned:
            pinned_genres = GenrePolicy(1, history, current=observed, axes=model.axes)
            attempts.append((pinned_genres, None, False))
            family = model.axes.get((observed or {}).get('genre'), (None, None))[0]
            if family:
                attempts.append((relaxed_genres, family, True))
            attempts.append((relaxed_genres, None, True))
        else:
            attempts.append((relaxed_genres, None, False))
        for attempt_genres, family, relaxed_genre in attempts:
            pool = _collect_unplayed_candidates(model, history, excluded, current=observed,
                                                     genres=attempt_genres if attempt_genres.pinned else None,
                                                     family=family, require_intensity=False,
                                                     nearest_intensity=True, other_anchors=other_anchors)
            pick = _nearest_intensity_pick(model, pool, history, target, feedback, attempt_genres,
                                                other_anchors=other_anchors, sequence=sequence)
            if pick is not None:
                result = {**pick, '_radio_relaxed_intensity': energy_token}
                if relaxed_genre:
                    result['_radio_relaxed_genre'] = pinned_token
                return result

    # Ensure any remaining unplayed eligible catalog track is chosen before replaying history.
    if not pinned and not intensity_active:
        pool = _collect_unplayed_candidates(model, history, excluded, current=observed,
                                                 require_intensity=True, other_anchors=other_anchors)
        pick = radio_ranking.choose(model, pool, history, target, feedback, relaxed_genres,
                            other_anchors=other_anchors, sequence=sequence)
        if pick is not None:
            return pick

    # 3. Every unplayed allowed track is exhausted: replay oldest played eligible track.
    return _replay_pick(model, history, hard_excluded, current=observed, other_anchors=other_anchors,
                             replay_history=replay_history)


def primary_next_track(model, history, *, excluded, target, feedback, current, mix_position, reserved):
    if (mix_position is not None and model.lazy_modes and model.cluster_members):
        return radio_tuned.live_energy_pick(model, history, target, feedback, excluded, current, mix_position, reserved)
    preference = radio_intensity.preference(model.tuning['energy'], mix_position, history[-1] if history else None,
                                            rng=model.rng)
    if preference is not None:
        excluded = set(excluded) | {t['key'] for t in history}
        context = model.cluster_for(target or current or history[-1]) if (target or current or history) else next(iter(model.pools))
        genres = GenrePolicy(model.tuning['theme'], history, current=current, axes=model.axes)
        groups = model._intensity_group_order(context, genres, excluded)
        eligible = model._intensity_candidates(history, excluded, genres, groups, preference, reserved=reserved)
        pick = radio_ranking.choose(model, eligible, history, target, feedback, genres, sequence=True, preference=preference)
        if pick is None and genres.pinned:
            return _catalog_pick(model, history, target, feedback, genres, excluded, sequence=True,
                                      preference=preference)
        return pick
    if model.cluster_members:
        excluded = set(excluded) | {t['key'] for t in history}
        observed = current or (history[-1] if history else None)
        destination = observed if model.tuning['theme'] == 1 else target or observed
        context = model.cluster_for(destination) if destination else next(iter(model.pools))
        genres = GenrePolicy(model.tuning['theme'], history, current=current, axes=model.axes)
        return _group_pick(model, context, history, target, feedback, genres, excluded, sequence=True,
                                anchor_track=destination)
    genres = GenrePolicy(model.tuning["theme"], history, current=current, axes=model.axes)
    excluded = set(excluded) | {t["key"] for t in history}
    if genres.pinned or genres.breadth == 1:
        return _genre_pick(model, history, target, feedback, genres, excluded, sequence=True)
    context = model._context(history)
    destination = model.cluster_for(target) if target else context
    # The middle follows nearby track groups. The eclectic side adds genre contrast.
    modes = [destination] if model.tuning["theme"] > .8 else list(dict.fromkeys((context, destination)))
    if genres.breadth:
        modes += [mid for mid in model._genre_modes(genres, excluded) if mid not in modes][:2]
    modes = list(dict.fromkeys(modes))
    order = modes + [mid for mid in model._neighbours(context) if mid not in modes]
    eligible, local = [], []
    wanted = radio_rotation.next_kind(history, model.tuning['comfort'])
    checked = set()
    for index, mid in enumerate(order[:GENRE_POOL_LIMIT], 1):
        checked.add(mid)
        eligible.extend(t for t in model._load(mid) if not track_excluded(t, excluded))
        if index < len(modes):
            continue
        tier = radio_ranking.eligible_tier(model, eligible, history, target, genres)
        if not any(radio_rotation.artist_gap(t, history) > radio_rotation.ARTIST_GAP
                   and model.fits(t, target) for t in tier):
            continue
        local = local or list(eligible)
        model._rotation_facts(tier)
        if any(t['_radio_rotation'] == wanted for t in tier):
            return radio_ranking.choose(model, eligible, history, target, feedback, genres, sequence=True)
    pick = radio_ranking.choose(model, local or eligible, history, target, feedback, genres, sequence=True)
    if pick is not None:
        return pick
    # Widen past the initial four groups if none yielded an eligible track.
    non_empty = 0
    widened = []
    for mid in model.pools:
        if mid in checked:
            continue
        found = [t for t in model._load(mid) if not track_excluded(t, excluded)]
        if not found:
            continue
        widened.extend(found)
        non_empty += 1
        if non_empty >= GENRE_POOL_LIMIT:
            break
    return radio_ranking.choose(model, widened, history, target, feedback, genres, sequence=True)
