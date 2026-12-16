"""Rank prepared recordings for tuned streams and reuse facts within one fill."""
from collections import defaultdict
import math

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.rec import radio_intensity, radio_ranking, radio_rotation
from yt_playlist.rec.radio_genres import GenrePolicy
from yt_playlist.rec.radio_identity import excluded as track_excluded
from yt_playlist.rec.radio_ranking import GENRE_POOL_LIMIT
from yt_playlist.rec.stored_radio import LOOKAHEAD as CLUSTER_POOL_LIMIT


def tuned_group_shortlist(model, history, excluded, genres, group_order, preference):
    pinned_genre = genres.key(genres.current) if genres.pinned and preference is not None else None
    rows = model.prepared.tuning_ranks('membership', energy=preference is not None,
                                      pinned_genre=pinned_genre,
                                      maximum_duration=model.maximum_length)
    if rows is None:
        return None
    used = {track['key'] for track in history}
    used.update(model.by_video[video]['key'] for video in excluded if video in model.by_video)
    order = {mid: index for index, mid in enumerate(dict.fromkeys([*group_order, *model.pools]))}
    by_group, catalog = defaultdict(list), defaultdict(list)
    eclectic = genres.breadth == 1 and genres.recent

    def priority(row):
        return radio_intensity.track_priority(row, preference)

    def contrast(row):
        return tuple(-value for value in genres.contrast(row)) if eclectic else ()

    for row in _eligible_tuning_ranks(model, rows, excluded, used, genres):
        if not math.isfinite(priority(row)):
            continue
        if row['purpose'] == 'catalog':
            catalog[priority(row)].append(row)
        elif row['mode_key'] in model.cluster_members:
            by_group[row['mode_key']].append(row)
    groups = []
    for mid, members in by_group.items():
        members.sort(key=lambda row: (priority(row), contrast(row), row['rank']))
        witness = members[0]
        groups.append((priority(witness), contrast(witness), order[mid], mid))
    shortlist = [row for _, _, _, mid in sorted(groups)[:GENRE_POOL_LIMIT] for row in by_group[mid][:16]]
    # Keep enough distinct catalog alternatives for all four heads.
    published = {row['key'] for row in shortlist}
    alternatives = {}
    for tier in sorted(catalog):
        for row in catalog[tier]:
            if row['key'] not in published:
                alternatives.setdefault(row['key'], row)
        if len(alternatives) >= 4:
            break
    shortlist.extend(list(alternatives.values())[:4])
    tracks = model.prepared.hydrate_tuning_ranks(shortlist)
    for row, track in zip(shortlist, tracks):
        if row['purpose'] == 'membership':
            track['_radio_mode'] = model.membership[track['key']] = row['mode_key']
        else:
            track['_radio_catalog_only'] = True
        track['_radio_catalog_score'] = row['score'] or 0
    model.retain(tracks)

    wanted = radio_rotation.next_kind(history, model.tuning['comfort'])
    if wanted == 'new' and not any(track['_radio_rotation'] == wanted for track in tracks):
        used.update(track['key'] for track in tracks)
        fresh = model.prepared.tuning_ranks('fresh', energy=preference is not None,
                                           maximum_duration=model.maximum_length)
        if fresh is None:
            reserve = model._fresh_reserve(excluded, used, genres)
        else:
            eligible = sorted((row for row in _eligible_tuning_ranks(model, fresh, excluded, used, genres)
                               if math.isfinite(priority(row))), key=priority)
            reserve = model.prepared.hydrate_tuning_ranks(eligible[:CLUSTER_POOL_LIMIT])
            for index, track in enumerate(reserve):
                track['_radio_catalog_score'] = 1 - index / CLUSTER_POOL_LIMIT
        model.retain(reserve)
        tracks.extend(track for track in reserve if track['_radio_rotation'] == 'new')
    model._read_vectors([track['key'] for track in tracks])
    return tracks


def _eligible_tuning_ranks(model, rows, excluded, used, genres):
    model._page_axes(model.read_store, rows)
    for row in rows:
        if row['key'] not in used and not track_excluded(row, excluded) and model._allowed(row) and genres.allows(row):
            yield row


def tuned_fill_picker(model, history, *, energy, current=None):
    """Share current candidate evidence across positions in one planning pass."""
    current_genre = GenrePolicy(model.tuning['theme'], history, current=current, axes=model.axes)
    pinned_genre = current_genre.key(current_genre.current) if current_genre.pinned else None
    return model.prepared.planning_fact(('radio-fill-picker', energy, pinned_genre),
        lambda: _ranked_fill_picker(model, history, energy, pinned_genre))


def fill_ranks(model, energy, pinned_genre):
    return model.prepared.tuning_ranks('membership', energy=energy or bool(model.tuning.get('journey')),
                                     include_fresh=True, pinned_genre=pinned_genre,
                                     maximum_duration=model.maximum_length)


def _ranked_fill_picker(model, history, energy, pinned_genre):
    rows = fill_ranks(model, energy, pinned_genre)
    if rows is None:
        return None
    model._page_axes(model.read_store, rows)
    video_keys = {row['video_id']: row['key'] for row in rows if row.get('video_id')}
    bands, catalog = defaultdict(list), defaultdict(list)
    for row in rows:
        if row['purpose'] == 'membership' and row['mode_key'] not in model.pools:
            continue
        if not model._allowed(row):
            continue
        if energy and not radio_intensity.allows(row, model.tuning['energy']):
            continue
        row.update(radio_rotation.metadata(dict(heard=row['heard'], owned=not row['_radio_fresh'],
                                                 last_started=row['last_started'], last_offered=row['last_offered'])))
        lane = catalog if row['purpose'] == 'catalog' else bands
        intensity = row['intensity_evidence']
        lane[None if intensity is None else radio_intensity.band(intensity)].append(row)
    model._artist_credits([row for lane in (bands, catalog) for rows in lane.values() for row in rows])
    hydrated = {}
    model._rotation_facts(history[-radio_rotation.WINDOW:])

    def pick(sequence, target, feedback, excluded, current, position, reserved, *, other_anchors=(),
             preferred_group=None, waypoints=(), recurring=None, record_recurring=False):
        check_cancellable_work()
        genre_history = [*sequence, *other_anchors] if other_anchors else sequence
        genres = GenrePolicy(model.tuning['theme'], genre_history, current=current, axes=model.axes)
        preference = radio_intensity.preference(model.tuning['energy'], position, sequence[-1] if sequence else None,
                                                 rng=model.rng)
        used = {track['key'] for track in sequence}
        used.update(model.by_video[video]['key'] for video in excluded if video in model.by_video)
        used.update(video_keys[video] for video in excluded if video in video_keys)
        model._artist_credits(sequence[-radio_rotation.ARTIST_GAP:])
        eligible = fill_tier(bands, catalog, preference, sequence, model.tuning['comfort'],
                                   used, excluded, genres, now=max(model.prepared_at, model.now_sampled_at))
        if not eligible:
            return None
        wanted = radio_rotation.next_kind(sequence, model.tuning['comfort'],
                                           {row['_radio_rotation'] for row in eligible})
        if reserved:
            eligible = [row for row in eligible if not track_excluded(row, reserved)] or eligible
        if other_anchors:
            eligible = radio_rotation.spaced(eligible, other_anchors) or eligible
        if waypoints:
            # A shortlist spanning four groups can let the same high-ranked
            # artist override both routes. Follow the waypoint within the
            # eligible tier before widening to its neighborhood.
            available = {row['mode_key'] for row in eligible}
            waypoint = next((group for group in waypoints if group in available), None)
            if waypoint is not None:
                eligible = [row for row in eligible if row['mode_key'] == waypoint]
        model._artist_credits([*eligible, *sequence[-radio_rotation.ARTIST_GAP:]])
        context = model.cluster_for(target or current) if target or current else model._context(sequence)
        if preferred_group is not None:
            context = preferred_group
        preferred = () if preferred_group is None else (preferred_group,)
        order = list(dict.fromkeys([*preferred, *model._ordered_track_groups(context), *model.pools]))
        if other_anchors and not genres.pinned:
            taken = {model.cluster_for(track) for track in other_anchors}
            order.sort(key=lambda group: group in taken)
        rows = _fill_shortlist(eligible, sequence, genres, order, wanted,
                                   now=max(model.prepared_at, model.now_sampled_at), spaced=True)
        missing = [row for row in rows if (row['pool_id'], row['rank']) not in hydrated]
        new = model.prepared.hydrate_tuning_ranks(missing)
        for row, track in zip(missing, new, strict=True):
            if row['purpose'] == 'membership':
                track['_radio_mode'] = model.membership[track['key']] = row['mode_key']
                track['_radio_catalog_score'] = row['score'] or 0
            elif row['purpose'] == 'fresh':
                track['_radio_catalog_score'] = 1 / (1 + row['rank'])
            else:
                track['_radio_catalog_score'] = 0.
            for field in ('_radio_rotation', '_radio_fresh', '_radio_last_started', '_radio_last_offered'):
                track[field] = row[field]
            track['_radio_intensity'] = row['intensity_evidence']
            track['_radio_intensity_confidence'] = row['intensity_confidence']
            track['_radio_chill'] = row['chill_evidence']
            hydrated[row['pool_id'], row['rank']] = track
        model._read_vectors([track['key'] for track in new])
        tracks = [hydrated[row['pool_id'], row['rank']] for row in rows]
        return radio_ranking.choose(model, tracks, sequence, target, feedback, genres, sequence=not other_anchors,
                            prefetched=True, other_anchors=other_anchors, recurring=recurring,
                            record_recurring=record_recurring, preference=preference, spaced=True)

    return pick


def finish_tuned_fill(model, tracks):
    picks = [track for track in tracks if '_radio_intensity' in track]
    for track in picks:
        track.pop('_radio_intensity')
        track.pop('_radio_intensity_confidence', None)
        track.pop('_radio_chill', None)
    model.retain(picks, rotation_loaded=True)


def fill_tier(bands, catalog, preference, history, comfort, used, excluded, genres, *, now):
    """Keep the due listening category before drawing its permitted intensity band."""
    def eligible(rows):
        matches = {}
        for row in rows:
            if row['key'] in used or track_excluded(row, excluded):
                continue
            label = row['genre']
            if label not in matches:
                matches[label] = genres.allows(row)
            if matches[label]:
                yield row

    available = [row for lane in (bands, catalog) for rows in lane.values() for row in eligible(rows)
                 if preference is None or radio_intensity.allows(row, preference.share)]
    available = radio_rotation.spaced(available, history) or available
    available = radio_rotation.prefer_other_artists(available, history)
    wanted = radio_rotation.next_kind(history, comfort, {row['_radio_rotation'] for row in available})
    if wanted is not None:
        available = [row for row in available if row['_radio_rotation'] == wanted]
    preference = radio_intensity.rested(preference, available, now)
    levels = defaultdict(lambda: ([], []))
    for row in available:
        priority = radio_intensity.track_priority(row, preference)
        levels[priority][row['purpose'] == 'catalog'].append(row)
    fresh_fallback = []
    for priority in sorted(levels):
        tier, exact_genre = levels[priority]
        members, fresh = {}, {}
        for row in tier:
            dest = fresh if row['purpose'] == 'fresh' else members
            dest.setdefault(row['key'], row)
        if wanted == 'new' and (members or fresh):
            return list({**fresh, **members}.values())
        if members:
            return list(members.values())
        if fresh and not fresh_fallback:
            fresh_fallback = list(fresh.values())
        if preference is None and fresh_fallback:
            return fresh_fallback
        if exact_genre:
            return exact_genre
    return fresh_fallback


def live_energy_pick(model, history, target, feedback, excluded, current, position, reserved, *,
                      other_anchors=()):
    with model.prepared.planning_read():
        evidence = [*history[-8:], *other_anchors]
        if current is not None:
            evidence.append(current)
        model.tuning_inputs(evidence, model.eligibility_at)
        picker = tuned_fill_picker(model, history, energy=True, current=current)
        if picker is None:
            return None
        pick = picker(history, target, feedback, excluded, current, position, reserved,
                      other_anchors=other_anchors)
        if pick is not None:
            finish_tuned_fill(model, [pick])
        return pick


def _fill_shortlist(rows, history, genres, order, wanted, *, now, spaced=False):
    if genres.breadth == 1:
        contrast = {label: genres.contrast({'genre': label}) for label in {row['genre'] for row in rows}}
        best = max(contrast.values())
        rows = [row for row in rows if contrast[row['genre']] == best]
    if not spaced:
        rows = radio_rotation.spaced(rows, history) or rows
    groups = defaultdict(list)
    for row in rows:
        groups[row['mode_key'] if row['purpose'] == 'membership' else None].append(row)
    group_rank = {group: index for index, group in enumerate(order)}
    members = sorted((group for group in groups if group is not None),
                     key=lambda group: (not any(row['_radio_rotation'] == wanted for row in groups[group]),
                                        group_rank[group]))
    # Only the shortlist needs vectors. The energy and genre tiers above
    # consider every eligible published recording.
    result = []
    for group in [*members[:GENRE_POOL_LIMIT], None]:
        ranked = sorted(groups[group], key=lambda row: (-radio_rotation.artist_gap(row, history),
            -(.2 * (row['score'] or 0) - radio_rotation.repetition(row, now)), row['rank']))
        result.extend(radio_rotation.reserve(ranked, 16, .5) if wanted is not None else ranked[:16])
    return result
