"""Seed offers, startup shortlists, gap picks, and catalog pools for On Air."""
from collections import defaultdict
import math

from yt_playlist.rec import radio_catalog, radio_intensity, radio_ranking, radio_rotation, recurring_choices
from yt_playlist.rec.radio_genres import GenrePolicy
from yt_playlist.rec.radio_identity import excluded as track_excluded
from yt_playlist.rec.radio_ranking import GENRE_POOL_LIMIT
from yt_playlist.rec.radio_startup import replayed_seed_keys, seed_artist, startup_shortlist
from yt_playlist.rec.stored_radio import LOOKAHEAD as CLUSTER_POOL_LIMIT


def gap_pick(candidates, history, *, excluded=(), mix_position=None, interval):
    """Give an unconnected Library recording an occasional listening opportunity."""
    if not history or len(history) % interval != interval // 2:
        return None
    excluded = set(excluded) | {track['key'] for track in history}
    used = {track['key'] for track in history} | candidates.blocked
    genres = GenrePolicy(candidates.tuning['theme'], history, axes=candidates.axes)
    preference = radio_intensity.preference(candidates.tuning['energy'], mix_position, history[-1], rng=candidates.rng)
    with candidates.prepared.planning_read():
        # Alternate owned Unplayed gaps with unheard Discovery gaps. Both
        # pages use actual queue offers, so weak evidence cannot hide one
        # recording indefinitely behind taste-ranked candidates.
        sources = ('gap_library_tracks', 'gap_discovery_tracks')
        if len(history) // interval % 2:
            sources = tuple(reversed(sources))
        for source in sources:
            rows = getattr(candidates.read_store.radio_catalog, source)(excluded=used)
            eligible = [row for row in rows if not track_excluded(row, excluded)
                        and candidates._allowed(row) and genres.allows(row)]
            candidates._artist_credits([*eligible, *history[-radio_rotation.ARTIST_GAP:]])
            spaced = radio_rotation.spaced(eligible, history)
            pool = spaced or eligible
            candidates.retain(pool)
            # Choose the intensity band before taking the least-offered
            # recording inside it. A one-row probe bypasses the mix bias.
            for row in radio_intensity.narrow(pool, preference):
                pick = radio_ranking.choose(candidates, [row], history, None, None, genres,
                                            sequence=True, preference=preference)
                if pick is not None:
                    return pick
    return None


def themed_pool(candidates, label, genres, excluded, used):
    """Refill an exhausted genre from the catalog with current suppressions."""
    eligible = [t for t in candidates.catalog_pools.get(label, ())
                if not track_excluded(t, excluded) and t["key"] not in used
                and candidates._allowed(t) and genres.allows(t)]
    if eligible:
        return eligible
    pool = radio_catalog.themed_pool(candidates.read_store, genres, excluded, used, candidates._allowed,
                                     limit=CLUSTER_POOL_LIMIT)
    candidates.catalog_pools[label] = pool
    for track in pool:
        candidates.by_key[track["key"]] = track
        if video := track.get('video_id'):
            candidates.by_video[video] = track
        if track["key"] not in candidates.index:
            candidates.index[track["key"]] = len(candidates.tracks)
            candidates.tracks.append(track)
    candidates._energy(pool)
    candidates._read_vectors([t["key"] for t in pool])
    return pool


def fallback_catalog_pool(candidates, excluded, used, genres):
    store = candidates.read_store
    if getattr(store, 'radio_catalog', None) is None:
        return []
    allowed = lambda t: (t['key'] not in used and not track_excluded(t, excluded)
                         and candidates._allowed(t) and (genres is None or genres.allows(t)))
    try:
        tracks = radio_catalog.fallback_pool(store, allowed, limit=CLUSTER_POOL_LIMIT)
    except Exception:
        return []
    if tracks:
        candidates.retain(tracks)
        candidates._read_vectors([t['key'] for t in tracks])
        candidates._energy(tracks)
    return tracks


def startup_tracks(candidates, history, count):
    """Fill the initial queue from one shortlist per visited prepared group."""
    # The untuned shortcut has no intensity policy. A steered session uses
    # the ordinary picker so startup cannot bypass its range and balance.
    if candidates.tuning['energy'] != .5 or not candidates.lazy_modes or not candidates.cluster_members:
        return None
    selected = []
    seed_group = candidates.cluster_for(history[0])
    neighbours = candidates._neighbours(seed_group)
    with candidates.prepared.planning_read():
        candidates.refresh_exclusions()
        for group in (seed_group, *neighbours):
            if group not in candidates.cluster_members:
                continue
            selected.extend(startup_shortlist(candidates.prepared, candidates.read_store, group, count - len(selected),
                                              [*history, *selected], allowed=candidates._allowed,
                                              axes=candidates._page_axes,
                                              sample=candidates.cluster_members[group] > 24))
            if len(selected) == count:
                break
    return selected


def seed_offer(candidates, n):
    candidates._load_taxonomy()
    candidates.refresh_exclusions()
    captured, recurring = candidates.recurring_now('radio_seed', candidates.prepared_at)
    candidates.seed_recurring = captured, recurring
    modes = list(candidates.pools)
    candidates.rng.shuffle(modes)
    if candidates.group_allocation or recurring:
        context_scores = candidates._recurring_group_scores(modes, recurring) if recurring else {}
        modes.sort(key=lambda mid: candidates._seed_priority(mid) * math.exp(-context_scores.get(mid, 0.)))
    if candidates.cluster_members:
        for mid in modes[:min(n, GENRE_POOL_LIMIT)]:
            candidates._cluster_pool(mid, [], set())
    pools = {}
    replayed = set()
    initial_batch = modes[:n]
    for mid in initial_batch:
        pools[mid] = candidates._initial_track_group_pool(mid)
    if pools:
        replayed.update(replayed_seed_keys(
            candidates.read_store, [track for pool in pools.values() for track in pool], candidates.eligibility_at))
    selected, used, artists = [], set(), defaultdict(int)
    for repeat in range(n):
        while len(selected) < n:
            added = False
            for mid in modes:
                if mid not in pools:
                    pools[mid] = candidates._initial_track_group_pool(mid)
                    if pools[mid]:
                        replayed.update(replayed_seed_keys(candidates.read_store, pools[mid], candidates.eligibility_at))
                eligible = [t for t in pools[mid]
                            if t['key'] not in used and t['key'] not in replayed and candidates._allowed(t)
                            and artists[seed_artist(t) or f"unknown:{t['key']}"] == repeat]
                if not eligible:
                    continue
                # The seed establishes the genre; an empty history cannot pin it.
                genres = GenrePolicy(.5, [], axes=candidates.axes)
                track = radio_ranking.choose(candidates, eligible, selected, None, None, genres,
                                             recurring=recurring, record_recurring=True)
                if track is None:
                    continue
                selected.append(track)
                used.add(track['key'])
                artists[seed_artist(track) or f"unknown:{track['key']}"] += 1
                added = True
                if len(selected) == n:
                    break
            if not added:
                break
        if len(selected) == n:
            break
    return selected


def recurring_group_scores(candidates, groups, recurring):
    groups = [key for key in groups if key in candidates.modes]
    if not groups:
        return {}
    candidates._load_taxonomy()
    return {key: recurring.score(recurring_choices.group_cues(candidates.modes[key], candidates.axes), genre_only=True)
            for key in groups}


def seed_priority(candidates, mid):
    # Keep every group in the rotation, but spend the earliest slots in
    # proportion to adaptive allocation when groups outnumber the offer.
    weight = .1 / len(candidates.pools) + .9 * candidates.group_allocation.get(mid, 0.)
    return -math.log(max(candidates.rng.random(), 1e-12)) / weight
