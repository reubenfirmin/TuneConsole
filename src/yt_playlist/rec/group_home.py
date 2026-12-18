"""Assemble real Home offers from prepared graph regions, without fitting on requests."""
from itertools import islice
import math
import random

from yt_playlist.core.activity import check_stopping
from yt_playlist.util.version_policy import VersionSelection
from yt_playlist.rec import artist_variety, group_fallback, group_learning, group_viz, home_vibe, mode_rules, mode_selection, rec_params
from yt_playlist.repos import live_group_queries


def inputs(store, now, preparation=None):
    head = (preparation['group_head'] if preparation is not None and 'group_head' in preparation
            else group_viz.prepared(store, shared=True))
    if not head:
        return None
    vibe_rank = preparation['vibe_rank'] if preparation is not None else home_vibe.ranker(store, now)
    return _flat_inputs(store, now, head, vibe_rank, preparation)


def _flat_inputs(store, now, head, vibe_rank, preparation):
    if not store.recommendations.available('home'):
        return None
    context = {'schema': 1, 'musical_groups': [
        {key: group.get(key) for key in ('group_id', 'name', 'size')}
        for group in head['groups']]}
    preview = {**head, 'context': context}
    recent = {} if vibe_rank.preset else (preparation or {}).get('recent_group_leans')
    allocation = group_learning.mix_allocation(store, head, now, recent=recent)
    return {'preview': preview, 'uses_preview': False, 'preview_manifest': False,
            'allocation': allocation,
            'context': {**context, 'at': now, 'group_allocation': allocation,
                        'group_choice_policy': group_learning.POLICY,
                        'group_choice_parameters': group_learning.choice_bandit.parameters(store)},
            'by_version': {group['group_id']: group for group in head['groups']},
            'meta': mode_rules.bundle_metadata(store),
            'vibe_rank': vibe_rank}


def current_context(store, data, now, *, steered):
    """Compose NOW when issuing a board, including when its pools are reused."""
    from yt_playlist.library import mix_listening
    from yt_playlist.rec import recurring_choices

    observed = mix_listening.observed_context(store, now)
    captured = recurring_choices.local_context(store, now, started_at=observed.get('session_started_at'),
        play_count=observed.get('session_plays'), previous_at=observed.get('last_play_at'),
        trajectory=observed.get('trajectory', ()))
    preview, baseline = data['preview'], data['allocation']
    allocation = baseline
    provenance = {'context': captured, 'projection': None}
    for pattern in recurring_choices.matching_corrections(
            store, now, 'mix_card', preview.get('generation'), captured,
            steered=steered, live=observed.get('supported_now', False)):
        allocation = group_learning.recurring_mix_allocation(store, preview, baseline, pattern)
        if allocation != baseline:
            provenance['projection'] = pattern.capture()
            break
    return {**data, 'allocation': allocation, 'base_allocation': baseline,
            'context': {**data['context'], 'recurring_selection': provenance}}


def assemble(store, now, epoch, data, *, include=(), avoid=(), by_group=False, version_policy=None):
    """Spend each current group's allocation once, borrowing a ready neighbor when needed."""
    from yt_playlist.rec import stored_groups
    with stored_groups.selection(store, now) as selected:
        boundary = selected.reader.vibe_predictions.match_boundary(selected.preset) if selected.preset else None
        return _assemble(store, epoch, data, include, avoid, selected, by_group, version_policy,
                         boundary=boundary)


def library_lanes(store, meta):
    comfort = meta.get('comfort_pool', 0) >= rec_params.get_param(store, 'comfort_min_pool')
    fourth = 'comfort' if comfort else 'temporal' if meta.get('year_cuts') else None
    lanes = ['wheelhouse', 'explore'] + ([fourth] if fourth else [])
    if comfort and meta.get('year_cuts'):
        lanes.append('temporal')
    return lanes


def _assemble(store, epoch, data, include, avoid, selected, by_group, version_policy=None, *, boundary=None):
    cap_artist = int(rec_params.get_param(store, 'modes_artist_cap'))
    cap_album = int(rec_params.get_param(store, 'modes_album_cap'))
    filter_key = (tuple(sorted(include)), tuple(sorted(avoid)))
    by_version = data['by_version']
    meta = data['meta']
    lanes = library_lanes(store, meta)
    vibe = data['vibe_rank']
    rng = random.Random(f"{epoch}:{filter_key}:{vibe.preset}")
    defer_temporal = selected.preset and lanes[-2:] == ['comfort', 'temporal']
    initial_lanes = lanes[:-1] if defer_temporal else lanes
    ranks, memberships, eligibility, scored_only = {}, {}, None, False
    if not by_group:
        ranks, memberships = selected.load_lanes(initial_lanes, memberships=data.get('memberships'))
        scored_only = bool(selected.preset and ranks)
        if selected.preset and not scored_only:
            ranks, memberships = selected.load_lanes(initial_lanes, memberships=memberships or None,
                                                      scored_only=False)
        eligibility = selected.lane_eligibility(ranks)
    cards, seen, used = [], set(), set()
    pending_display = []
    adjacent = {}

    def neighbors(identity):
        if identity not in adjacent:
            adjacent[identity] = live_group_queries.adjacent_groups(selected.reader.conn, identity)
        return adjacent[identity]

    for lane in lanes:
        if lane == 'temporal' and any(card['lane'] == 'comfort' for card in cards):
            continue
        check_stopping()
        lane_ranks, lane_eligibility, lane_scored_only = ranks, eligibility, scored_only
        if lane == 'temporal' and defer_temporal:
            lane_ranks, memberships = selected.load_lanes([lane], memberships=memberships)
            lane_eligibility = selected.lane_eligibility(lane_ranks)
            lane_scored_only = bool(selected.preset)
        groups = {} if by_group else selected.lane_groups(
            lane_ranks, memberships, lane, epoch, include, avoid, seen, meta, eligibility=lane_eligibility)
        fallback = {}
        memberships_active = bool((version_policy or {}).get('confirmed_memberships'))

        def members(version):
            # The weighted draw precedes any candidate read. A sparse winner can
            # borrow along the same edges, sharing each visited group within this lane.
            if by_group and version in by_version and version not in groups:
                groups[version] = selected.group_members(version, lane, epoch, include, avoid, seen, meta)
            return groups.get(version)

        def choose_tracks(version):
            if version not in fallback:
                if groups is None:
                    fallback[version] = selected.tracks(version, lane, epoch, include, avoid, seen,
                                                        cap_artist, cap_album, meta, version_policy=version_policy)
                elif members(version) is None or (by_group and not groups[version]):
                    fallback[version] = []
                else:
                    fallback[version] = _group_tracks(version, members, data, cap_artist, cap_album,
                        neighbors=neighbors,
                        version_policy=version_policy,
                        order=selected.vibe_order if selected.preset else None)
            return fallback[version]

        def choose(minimum=mode_selection.PROTO_SIZE):
            return _choose_group(data, used, rng, choose_tracks, neighbors,
                minimum=minimum,
                affinity=(lambda track: selected.affinities[track['key']]) if selected.preset else None)

        choice = None
        if boundary is not None and groups:
            available_groups = groups
            groups = {version: [track for track in members if
                       (score := selected.affinities[track['key']]) is not None and score >= boundary]
                      for version, members in available_groups.items()}
            choice = choose()
            if choice is None:
                groups = available_groups
                fallback.clear()
        if choice is None:
            choice = choose()
        if choice is None and lane_scored_only and groups is not None:
            # Sparse scores or active filters may leave no group with a full mix.
            lane_ranks, memberships = selected.load_lanes([lane], memberships=memberships or None,
                                                          scored_only=False)
            groups = selected.lane_groups(lane_ranks, memberships, lane, epoch, include, avoid, seen, meta,
                                          eligibility=selected.lane_eligibility(lane_ranks))
            fallback.clear()
            choice = choose()
        if choice is None and memberships_active:
            choice = choose(minimum=4)
        if choice is None:
            continue
        version, items, allocation = choice
        group = by_version[version]
        # Rotate through a bounded ranked head rather than replaying the same
        # twelve tracks each time this region returns.
        start = (epoch * 3) % max(1, min(len(items), mode_selection.PROTO_SIZE * 2))
        rotated = items[start:] + items[:start]
        size = mode_selection.PROTO_SIZE
        items = list(islice(rotated, size))
        if not selected.preset:
            if by_group:
                items = selected.reader.recommendations.selected_group_tracks(selected.source(lane), items)
            selected.default_affinity(items)
            if not by_group:
                selected.reader.recommendations.explain_candidates(selected.source(lane), items)
        cards.append({'lane': lane, 'label': mode_rules._CARD_LABELS.get(lane,
                         mode_rules._BAND_LABELS[epoch % 3]),
                      'mode_id': None, 'ranker': 'musical-group', 'tracks': items,
                      'group_id': group['group_id'],
                      'group_name': group['name'],
                      'allocation_evidence': allocation})
        if memberships_active and groups is not None and len(items) < size:
            chosen = {track['key'] for track in items}
            versions = VersionSelection(version_policy, existing=chosen)
            if any(track['key'] not in chosen and not versions.permits(track['key']) for track in groups[version]):
                cards[-1]['version_notice'] = 'Additional versions were left out of this mix.'
        if selected.preset and groups is not None:
            pending_display.append(cards[-1])
        seen.update(t['key'] for t in items)
        used.add(version)
    if pending_display:
        selected.hydrate(pending_display)
        cards = [card for card in cards if len(card['tracks']) >= 4]
    for card in cards:
        if card['lane'] == 'temporal':
            card['tracks'] = [{**track, 'reason': '', 'lane': 'temporal'} for track in card['tracks']]
    return cards


def _group_tracks(version, members, data, artist_cap, album_cap, *, neighbors, version_policy=None, order=None):
    """Exhaust artist variety along musical connections before relaxing caps."""
    size = mode_selection.PROTO_SIZE
    selection = artist_variety.Selection(artist_cap, album_cap, limit=size * 3,
        minimum=size, unique_edits=order is not None, version_policy=version_policy)
    group = data['by_version'][version]
    versions = {item['id']: item['group_id'] for item in data['preview']['groups']}
    for identity in group_fallback.nearby(group['id'], neighbors):
        rows = members(versions.get(identity)) or ()
        for track in order(rows) if order else rows:
            full = selection.add(track)
            if full or identity != group['id'] and len(selection.selected) >= size:
                break
        if len(selection.selected) >= size:
            break
    return selection.finish()


def _vibe_weight(items, affinity):
    scores = [fit for track in items[:mode_selection.PROTO_SIZE] if (fit := affinity(track)) is not None]
    # Keep similar groups available for rotation. Missing scores add no evidence.
    return math.exp(sum(scores) / len(scores)) if scores else 1


def _choose_group(data, used, rng, choose_tracks, neighbors, *, minimum, affinity=None):
    """Draw a starting group before checking its tracks or walking its boundary."""
    bounds = []
    maximum = math.e if affinity is not None else 1.
    groups = {group['id']: group for group in data['preview']['groups']}
    for position, group in enumerate(groups.values()):
        version = group['group_id']
        weight = data['allocation'].get(version, 0.)
        if weight <= 0 or version in used or not group.get('display', True):
            continue
        draw = -math.log(max(rng.random(), 1e-12))
        bounds.append((draw / max(weight * maximum, 1e-12), position, group['id'], weight, draw))
    best = (math.inf, math.inf)
    winner = None
    baseline = data.get('base_allocation', data['allocation'])
    for lower, position, identity, weight, draw in sorted(bounds):
        check_stopping()
        if (lower, position) >= best:
            break
        # Yield the source before fetching neighbors. Only a source unable to
        # supply this card needs a route to a related usable group.
        candidate = None
        for other in group_fallback.nearby(identity, neighbors):
            group = groups.get(other)
            if group is None or not group.get('display', True) or group['group_id'] in used:
                continue
            items = choose_tracks(group['group_id'])
            if len(items) >= minimum:
                candidate = group['group_id'], items
                break
        if candidate is None:
            continue
        version, items = candidate
        factor = _vibe_weight(items, affinity) if affinity is not None else 1.
        score = (draw / max(weight * factor, 1e-12), position)
        if score < best:
            best = score
            winner = version, items, {'baseline': baseline.get(groups[identity]['group_id'], 0.),
                                      'projected': weight}
    return winner
