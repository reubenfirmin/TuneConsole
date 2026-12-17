"""One resumable turn over changed recordings and the rest of the catalog."""

import numpy as np

from yt_playlist.core import personal_score_cache
from yt_playlist.core.recommendation_pools import RankingChange
from yt_playlist.rec import (candidate_policy, eligibility, home_vibe, musical_character,
                             radio_intensity, rec_params, score_weights)
from yt_playlist.rec.mode_rules import CARD_SURFACES

VIBE_LANES = (*CARD_SURFACES, 'temporal:0', 'temporal:1', 'temporal:2')


def started(store):
    return store.recommendations.pool('home', 'all', 'explore') is not None


def _placements(reader, subjects, cached, now, year_cuts):
    scores = cached.recording_scores if cached else {}
    cuts = cached.deep_cuts if cached else {}
    seeds = cached.seeds if cached else ()
    keys = [row['identity_key'] for row in subjects.values() if row]
    blocked = eligibility.home_exclusions(reader, keys, now)
    muted = reader.rec_model.muted_artists(now)
    library, discoveries = [], []
    for row in subjects.values():
        if row and row['identity_key'] not in blocked:
            (library if row['in_library'] else discoveries).append(row['identity_key'])
    tracks = reader.rec_query.group_candidates(library)
    history = {row['key']: row for row in reader.rec_candidates.comfort_facts(library)}
    fresh = reader.discovery.discovered_tracks_by_keys(discoveries, available_only=True)
    weights = reader.rec_model.get_weights(now=now, revert_halflife_d=rec_params.get_param(
        reader, 'weight_revert_halflife_d'))
    rest = candidate_policy.comfort_criteria(now, rec_params.get_param(reader, 'comfort_min_plays'),
                                           rec_params.get_param(reader, 'comfort_recency_full_days'))
    result = {lane: {rid: RankingChange(rid, None) for rid in subjects} for lane in CARD_SURFACES}
    for key, track in tracks.items():
        if key not in history or track['artist'] in muted:
            continue
        rid, heard = track['recording_id'], history[key]
        plays, last = heard['plays'], heard['last_played']
        fit = scores.get(key)
        # A cold import has no model yet. Keep playable tracks available behind
        # modeled matches, with no invented taste score.
        priority = (fit or 0.) * weights.get('lane:neighbourhood', 1.)
        cut = cuts.get(key, 0.) * weights.get('lane:deep_cut', 1.)
        if cut and (cut > priority or key in seeds):
            result['wheelhouse'][rid] = RankingChange(rid, -cut, fit,
                f"A deep cut from {track['artist']}, who you play a lot", 'deep_cut')
        elif key not in seeds:
            result['wheelhouse'][rid] = RankingChange(rid, -priority, fit,
                'In your taste neighbourhood' if priority > 0 else '', 'neighbourhood')
        discovery = cached.ranking.explore.get(key, 0.) if cached and cached.ranking else (fit or 0.)
        reason = 'Never played, from your library' if not plays else f'Played {plays}×, worth another spin'
        result['explore'][rid] = RankingChange(rid, -discovery, discovery, reason, 'explore')
        if (heard['liked'] or plays >= rest.repeated_plays) and (last is None or last <= rest.month):
            # Favor the longer rest between recordings with the same play count.
            # Quantize recency to whole days so idle sweeps stay idempotent.
            days = max(0, int((now - last) // 86400)) if last is not None else None
            recency = 0. if days is None else 1. / (1 + days)
            result['comfort'][rid] = RankingChange(rid, -1 + 1 / (2 + plays - recency), plays,
                "A favorite you haven't reached for lately", 'comfort')
    if fresh:
        axes = reader.genres.feature_axes(row['genre'] for row in fresh.values() if row['genre'])
        families = {key: axes[row['genre']][0] if row['genre'] else None for key, row in fresh.items()}
        weights = score_weights.discovery_album_facet_weights(reader, set(families.values()), now, recent={})
        cap = rec_params.get_param(reader, 'axis_weight_cap')
        for key, row in fresh.items():
            weight, fit = weights[families[key]], scores.get(key)
            if weight is None or row['artist'] in muted or not row['video_id']:
                continue
            if fit is None and not (row['genre'] or row['year'] or row['audio']):
                continue
            rid = row['recording_id']
            value = fit * min(cap, weight) if fit is not None else None
            result['fresh'][rid] = RankingChange(rid, -(value or 0.), value, '', 'cold')
    changes = {('home', 'all', lane): tuple(rows.values()) for lane, rows in result.items()}
    changes['fresh', 'all', 'fresh'] = changes['home', 'all', 'fresh']
    profiles = musical_character.load(reader, keys)
    genres = reader.rec_query.track_genres(keys)
    years = reader.rec_query.years_for(library) if year_cuts else {}
    radio = []
    vibes = {('vibe:' + preset, '', lane): [] for preset in home_vibe.PRESETS for lane in VIBE_LANES}
    for rid, row in subjects.items():
        key = row['identity_key'] if row else None
        item = {'musical': profiles.get(key)}
        if key:
            value = musical_character.intensity(item)
            radio.append(RankingChange(rid, rid, cached.radio_scores.get(key) if cached else None,
                                       intensity_band=radio_intensity.band(value),
                                       genre_key=genres.get(key) or ''))
        else:
            radio.append(RankingChange(rid, None))
        lanes = {lane: rows[rid].score for lane, rows in result.items() if rows[rid].order_key is not None}
        if 'explore' in lanes:
            # Strong matches from the entire playable Library can enter either card.
            lanes.setdefault('wheelhouse', None)
            if year := years.get(key):
                band = sum(year > cut for cut in year_cuts)
                lanes[f'temporal:{band}'] = None
        for preset in home_vibe.PRESETS:
            fit = home_vibe.affinity(item, preset)
            for lane in VIBE_LANES:
                order = (1. if fit is None else -fit) if lane in lanes else None
                vibes['vibe:' + preset, '', lane].append(RankingChange(rid, order, lanes.get(lane)))
    changes['radio', 'all', 'membership'] = radio
    changes.update(vibes)
    return changes


def run_batch(store, now, *, limit=64, catch_up=True, allow_new_sweep=True):
    """Keep the last completed score distribution usable through an import."""
    cached = personal_score_cache.get(store)
    with store.read_view(pinned=True) as reader:
        subjects, progress, changed = reader.recommendations.repository.ranking_batch(
            limit, allow_new_sweep=allow_new_sweep)
        if progress is None:
            return False
        cuts = _year_cuts(reader)
        placements = _placements(reader, subjects, cached, now, cuts) if subjects else {}
    store.recommendations.apply_ranking_batch(placements, progress, now, cuts)
    return changed or (catch_up and bool(progress[1]))


def year_cuts(years):
    dated = sorted(year for year in years.values() if year)
    return [int(value) for value in np.percentile(dated, [33, 66])] if len(dated) >= 30 else None


def _year_cuts(reader):
    if reader.recommendations.repository.sweep_underway():
        meta = reader.recommendations.pool('home', 'all', 'explore') or {}
        return [meta['year_low'], meta['year_high']] if meta.get('year_low') is not None else None
    return year_cuts(reader.rec_query.years_for(reader.rec_query.library_keys()))
