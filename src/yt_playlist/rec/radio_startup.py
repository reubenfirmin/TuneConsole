"""Eligibility and bounded selection for On Air's initial queue."""
from collections import Counter, defaultdict
from contextlib import nullcontext
import hashlib
import math
import random

from yt_playlist.rec import group_learning, group_viz, musical_character, radio_rotation, radio_tuning, rec_params

SEED_REST_DAYS = 7
SEED_REPLAY_LIMIT = 2


def replayed_seed_keys(reader, tracks, now):
    """Rest automatic starter suggestions while recent listening is repeated."""
    counts = reader.radio_catalog.seed_listening_counts(
        (track['key'] for track in tracks), now, days=SEED_REST_DAYS)
    return {key for key, count in counts.items() if count >= SEED_REPLAY_LIMIT}


def seed_artist(track):
    """Compare the displayed artist credit across every source of a recording."""
    return ' '.join((track.get('artist') or '').casefold().split())


def diverse_seed_rows(rows, count):
    """Spend one card per artist before repeating, then balance thin catalogs."""
    result, used, artists = [], set(), Counter()
    for repeat in range(count):
        for row in rows:
            key = row['key']
            artist = seed_artist(row) or f'unknown:{key}'
            if key in used or artists[artist] != repeat:
                continue
            result.append(row)
            used.add(key)
            artists[artist] += 1
            if len(result) == count:
                return result
    return result


def allowed_seed(track, blocked, muted, maximum, genre_allowed):
    return ((track.get('recording_id') or track.get('video_id')) and track.get('key') and track['key'] not in blocked
            and track.get('available') != 0
            and (track.get('artist') or '').casefold() not in muted
            and genre_allowed(track.get('genre'))
            and (not track.get('duration') or track['duration'] <= maximum))


def eligible_seeds(store, tracks, now, *, current=None, automatic=False):
    """Recheck a saved offer in place, preserving its order and attribution."""
    if not tracks:
        return []
    with (nullcontext(store) if getattr(store, '_read_only', False) else store.read_view()) as reader:
        if current is None:
            current = reader.rec_eligibility.offered_recordings(track.get('key') for track in tracks)
            by_recording = True
        else:
            by_recording = False
        maximum = 60 * rec_params.get_param(reader, 'max_track_minutes')
        allowed, _ = _seed_eligibility(reader, current.values(), now, maximum, automatic=automatic)
        result = []
        for offered in tracks:
            track = current.get(offered.get('key') if by_recording else offered.get('video_id'))
            if track and track['key'] == offered.get('key') and allowed(track):
                result.append({**offered, **track})
        return _rotation_facts(reader, result)


def _seed_eligibility(reader, rows, now, maximum, *, automatic):
    rows = list(rows)
    blocked = reader.rec_model.suppressed_keys('for_you', now, keys={row['key'] for row in rows}, check_genres=False)
    if automatic:
        blocked = blocked | replayed_seed_keys(reader, rows, now)
    muted = {artist.casefold() for artist in reader.rec_model.muted_artists()}
    weights = reader.rec_model.get_weights(now=now)
    axes = reader.genres.feature_axes({row.get('genre') for row in rows})

    def genre_allowed(label):
        family, subgenre = axes.get(label, ('', None))
        return weights.get(f'genre:{family}', 1) != 0 and weights.get(f'genre:{subgenre}', 1) != 0

    return lambda row: allowed_seed(row, blocked, muted, maximum, genre_allowed), axes


def _rotation_facts(reader, tracks):
    rotation = reader.radio_catalog.rotation_facts(track['key'] for track in tracks)
    return [{**track, **radio_rotation.metadata(rotation.get(track['key']))} for track in tracks]


def recurring_context(store, now, decision, generation, axes, tuning, history=(), started_at=None, *, observed_plays=0):
    from yt_playlist.library import mix_listening
    from yt_playlist.rec import recurring_choices

    observed = mix_listening.observed_context(store, now)
    captured = recurring_choices.local_context(store, now, history=history, axes=axes,
        started_at=started_at or observed.get('session_started_at'), previous_at=observed.get('last_play_at'),
        trajectory=observed.get('trajectory', ()),
        play_count=observed_plays if started_at is not None else observed.get('session_plays'))
    steered = any(tuning.get(key) != default for key, default in radio_tuning.DEFAULTS.items())
    live = observed.get('supported_now', False) or (
        observed_plays > 0 and observed_plays >= rec_params.setting_param(store.settings, 'now_min_events'))
    correction = recurring_choices.correction(store, now, decision, generation, captured,
        steered=steered or 'journey' in tuning, live=live)
    return captured, correction


def starter_tracks(reader, now, count=16):
    """Select starter cards from published ranks without creating a session planner."""
    from yt_playlist.rec import recurring_choices

    maximum = rec_params.max_track_duration_s(reader)
    head = group_viz.prepared(reader, shared=True)
    rows = reader.radio_catalog.starter_group_tracks(count, maximum)
    allowed, axes = _seed_eligibility(reader, rows, now, maximum, automatic=True)
    rows = [row for row in rows if allowed(row)]
    if not rows:
        rows = reader.radio_catalog.starter_library_tracks(maximum)
        allowed, axes = _seed_eligibility(reader, rows, now, maximum, automatic=True)
        rows = [row for row in rows if allowed(row)]
    if not rows:
        return [], {}, None

    groups = defaultdict(list)
    for row in rows:
        groups[row.get('_radio_mode')].append(row)
    head = head if None not in groups else None
    definitions = {group['group_id']: group for group in head['groups']
                   if group['group_id'] in groups} if head else {}
    allocation = group_learning.mix_allocation(reader, head, now) if definitions else {}
    group_labels = {label for group in definitions.values() for label, _ in group.get('genres', ())}
    axes.update(reader.genres.feature_axes(group_labels - axes.keys()))
    captured, correction = recurring_context(reader, now, 'radio_seed', None, axes, radio_tuning.DEFAULTS)

    def group_order(version):
        group = definitions.get(version, {})
        weight = .1 / len(groups) + .9 * allocation.get(group.get('group_id'), 0.)
        if correction:
            weight *= math.exp(correction.score(recurring_choices.group_cues(group, axes), genre_only=True))
        return random.expovariate(weight)

    ranked, used = [], set()
    for pool in groups.values():
        del pool[count:]
    ordered = sorted(groups, key=group_order)
    if correction:
        profiles = musical_character.load(reader, [row['key'] for version in ordered[:count] for row in groups[version]])
        for version in ordered[:count]:
            for i, row in enumerate(groups[version]):
                row['musical'] = profiles.get(row['key'])
                baseline = 1. / (1 + i)
                row['_recurring_baseline'] = baseline
                row['_recurring_projected'] = baseline + correction.score(
                    recurring_choices.track_cues(row, axes), genre_only=False)
            groups[version].sort(key=lambda row: -row['_recurring_projected'])
    total = sum(len(pool) for pool in groups.values())
    while len(ranked) < total:
        old_count = len(ranked)
        for version in ordered:
            pick = next((row for row in groups[version] if row['key'] not in used), None)
            if pick is not None:
                ranked.append(pick)
                used.add(pick['key'])
        if len(ranked) == old_count:
            break
    if len({seed_artist(row) or row['key'] for row in ranked}) < count:
        fallback = reader.radio_catalog.starter_library_tracks(maximum)
        allowed, _ = _seed_eligibility(reader, fallback, now, maximum, automatic=True)
        ranked.extend(row for row in fallback if row['key'] not in used and allowed(row))
    selected = diverse_seed_rows(ranked, count)
    profiles = musical_character.load(reader, [row['key'] for row in selected]) if not correction else {}
    for track in selected:
        if track['key'] in profiles:
            track['musical'] = profiles[track['key']]
        if 'pool_generation' in track:
            track['serving_context'] = {'recommendation_generation_id': track['pool_generation'],
                'recommendation_pool_id': track['pool_id'], 'recommendation_pool_rank': track['pool_rank']}
    context = {'recommendation_generations': sorted({row['pool_generation'] for row in selected if 'pool_generation' in row})}
    if definitions:
        context['musical_groups'] = [{key: group[key] for key in ('group_id', 'name')}
                                     for group in definitions.values()]
    recurring = recurring_choices.snapshot('radio_seed', captured, {
        (row.get('video_id') or row['key']): {'cues': recurring_choices.track_cues(row, axes),
                         'baseline': row.get('_recurring_baseline'), 'projected': row.get('_recurring_projected')}
        for row in selected}, correction)
    return _rotation_facts(reader, selected), context, recurring


def startup_shortlist(prepared, reader, group, count, history, *, allowed, axes, sample):
    pool = prepared.tracks('radio', group, 'membership', allowed=allowed, reader=reader,
        used={track['key'] for track in history}, limit=24, include_display=False,
        sample_membership=sample, prepare_page=axes)
    return _select_startup(pool, reader, group, count, history, allowed, prepared.comfort,
                           lambda keys: prepared.track_facts('rotation', keys, reader.radio_catalog.rotation_facts))


def _select_startup(pool, reader, group, count, history, allowed, comfort, rotation_facts):
    preferred = reader.tracks.preferred_playback_sources(track['video_id'] for track in pool)
    pool = [{**track, **preferred.get(track['video_id'], {}), '_radio_mode': group} for track in pool]
    facts = rotation_facts({track['key'] for track in pool})
    for track in pool:
        track.update(radio_rotation.metadata(facts.get(track['key'])))
    _artist_credits(reader, [*pool, *history[-radio_rotation.ARTIST_GAP:]])
    return _pick_startup(pool, count, history, allowed, comfort)


def _artist_credits(reader, tracks):
    credits = reader.artists.track_keys(keys={track['key'] for track in tracks})
    for track in tracks:
        track['artist_ids'] = sorted(credits.get(track['key'], ()))


def _pick_startup(pool, count, history, allowed, comfort):
    picks = []
    for _ in range(count):
        sequence = [*history, *picks]
        keys = {t['key'] for t in sequence}
        available = [track for track in pool if track['key'] not in keys and allowed(track)]
        if not available:
            break
        gap = max(radio_rotation.artist_gap(track, sequence) for track in available)
        tier = [track for track in available if radio_rotation.artist_gap(track, sequence) == gap]
        rotation = radio_rotation.source(tier, sequence, comfort)
        # Prefer a prepared length within the same rotation and spacing tier.
        # An unmeasured successor would require a provider call before saving.
        pick = dict(next((track for track in rotation if track.get('duration')), rotation[0]))
        radio_rotation.issue(pick)
        picks.append(pick)
    return picks


def prepared_launch_tracks(reader, history, count, now, maximum, *, selected=None):
    """Validate the selection and pick successors using one set of current facts."""
    seed = history[0]
    pools = reader.radio_catalog.launch_pools(seed['key'])
    if not pools:
        return []
    records = reader.rec_model.weight_records()
    muted = {artist.casefold() for artist in reader.rec_model.muted_artists()}
    weights = reader.rec_model.get_weights(now=now, records=records)
    genre_mutes = {axis for axis, value in weights.items() if axis.startswith('genre:') and value == 0}

    def candidates(pool, selection):
        tracks = _launch_pool_tracks(reader, pool, seed['key'], now) if pool else []
        keys = {track['key'] for track in tracks}
        labels = {track.get('genre') for track in tracks} if genre_mutes else set()
        if selection is not None:
            keys.add(selection['key'])
            if genre_mutes:
                labels.add(selection.get('genre'))
        blocked = reader.rec_model.suppressed_keys('for_you', now, keys=keys, records=records)
        axes = reader.genres.feature_axes(labels) if labels else {}

        def genre_allowed(label):
            family, genre = axes.get(label, ('', None))
            return f'genre:{family}' not in genre_mutes and f'genre:{genre}' not in genre_mutes

        def allowed(track):
            return allowed_seed(track, blocked, muted, maximum, genre_allowed)

        if selection is not None and not allowed(selection):
            return None
        facts = reader.radio_catalog.rotation_facts(keys)
        if selection is not None:
            seed.update(radio_rotation.metadata(facts.get(selection['key'])))
            radio_rotation.issue(seed)
        for track in tracks:
            track.update(radio_rotation.metadata(facts.get(track['key'])))
        _artist_credits(reader, [*tracks, *history[-radio_rotation.ARTIST_GAP:]])
        return [track for track in tracks if allowed(track)]

    group, reserve = pools.get('radio'), pools.get('home')
    tracks = candidates(group or reserve, selected)
    if tracks is None:
        return []
    comfort = radio_tuning.DEFAULTS['comfort']
    picks = _pick_startup(tracks, count, history, lambda _: True, comfort)
    # A single-artist group has enough songs to fill the queue but cannot keep
    # them spaced. Try the reserve before relaxing, while the picks are still
    # tentative. Scarce libraries can still continue from the combined pool.
    if group and reserve and len(radio_rotation.spaced_prefix(picks, history)) < count:
        tracks.extend(candidates(reserve, None))
        picks = _pick_startup(tracks, count, history, lambda _: True, comfort)
    return picks


def _launch_pool_tracks(reader, pool, seed_key, now):
    size, limit = pool['eligible_count'], 48
    seed_bytes = repr((seed_key, int(now // 7200))).encode()
    start = int.from_bytes(hashlib.sha256(seed_bytes).digest()[:8]) % size if size > limit else 0
    wrap = max(0, start + limit - size) if start else 0
    tracks = reader.radio_catalog.starting_group_tracks(pool['id'], start, limit, wrap,
        group_key=pool['mode_key'])
    for track in tracks:
        track.update(_radio_catalog_score=track['score'] or 0,
                     serving_context={'recommendation_generation_id': pool['generation_id'],
                                      'recommendation_pool_id': pool['id'],
                                      'recommendation_pool_rank': track['pool_rank']})
        if pool['surface'] == 'radio':
            track['_radio_mode'] = pool['mode_key']
    return tracks
