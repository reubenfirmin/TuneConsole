"""Radio ranking on captured similarities, taxonomy decisions and musical facts."""
from heapq import nlargest

from yt_playlist.rec import journeys, musical_character, radio_intensity, radio_rotation, radio_tuning
from yt_playlist.rec.radio_identity import excluded as track_excluded
from yt_playlist.util import genre_map
from yt_playlist.util.version_policy import VersionSelection

GENRE_POOL_LIMIT = 4
SEQUENCING_LOOKAHEAD = 8
SEQUENCING_SCORE_RANGE = .18
ENERGY_ARC_SPAN = 6
TIE_BREAK_SPAN = .02


def eligible_page(rows, seen, excluded, allowed, limit):
    """Select a page from supplied eligibility and exact recording/YouTube source facts."""
    if limit <= 0:
        return []
    selected, used = [], set(seen)
    for row in rows:
        track = dict(row)
        if track['key'] in used or track_excluded(track, excluded) or not allowed(track):
            continue
        used.add(track['key'])
        selected.append(track)
        if len(selected) == limit:
            break
    return selected


def candidate_score(track, *, prior, recent, target, feedback, tuning, breadth, genre_bonus,
                    now_share=0, now_gain=0, group_share=0):
    score, continuity = .2 * prior + .15 * group_share, 1 - breadth
    if recent and continuity:
        weights = [.8 ** age for age in range(len(recent))]
        score += continuity * .3 * sum(w * value for w, value in zip(weights, recent)) / sum(weights)
        score += continuity * .25 * recent[0]
    if target is not None and continuity:
        score += continuity * (.2 + .9 * tuning['theme']) * target
    familiarity = min(1., (track.get('plays') or 0) / 10 + .5 * bool(track.get('liked'))
                      + .3 * bool(track.get('_radio_comfort')))
    score += .7 * tuning['comfort'] * familiarity
    score += genre_bonus + sum(strength * max(0, similarity - .45) for strength, similarity in feedback)
    return radio_tuning.now_bonus(score, now_share, now_gain)


def _sequence_features(track, axes):
    genre = track.get('genre') or ''
    year = str(track.get('year') or '')
    intensity = (track['_radio_intensity'] if '_radio_intensity' in track
                 else musical_character.intensity_evidence(track)[0])
    return {'artist': track.get('artist'), 'artist_ids': track.get('artist_ids'),
            'genre': genre, 'family': axes.get(genre, (None, None))[0] or genre_map.family(genre),
            'energy': intensity,
            'decade': int(year) // 10 * 10 if year.isascii() and year.isdecimal() and len(year) == 4 else None,
            'plays': track.get('plays') or 0, 'recency': track.get('_radio_last_started') or 0}


def select_next(eligible, history, *, comfort, now, score, similarity, other_anchors, rng,
                journey=None, axes=None, draw_key=None, intensity=False):
    """Select within the eligible listening rotation, with bounded tie-breaking."""
    source = radio_rotation.source(eligible, history, comfort)
    jitter = {}

    def rank(track):
        token = draw_key(track['key']) if draw_key else track['key']
        if token not in jitter:
            jitter[token] = rng.random() * TIE_BREAK_SPAN
        # Confidence nudges otherwise similar choices; it never excludes an
        # estimate or weakens the session's raw-intensity range checks.
        confidence = ((track['_radio_intensity_confidence'] if '_radio_intensity_confidence' in track
                       else musical_character.intensity_confidence(track)) if intensity else None)
        return (score(track) - radio_rotation.repetition(track, now)
                - .8 * max((similarity(track, anchor) for anchor in other_anchors), default=0)
                + TIE_BREAK_SPAN * (confidence or 0)
                + jitter[token])

    if journey:
        if draw_key:
            preferred = {}
            for track in source:
                token, value = draw_key(track['key']), rank(track)
                if token not in preferred or value > preferred[token][0]:
                    preferred[token] = value, track
            ranking = preferred.values()
        else:
            ranking = ((rank(track), track) for track in source)
        ranked = nlargest(SEQUENCING_LOOKAHEAD, ranking, key=lambda row: row[0])
        floor = ranked[0][0] - SEQUENCING_SCORE_RANGE
        shortlist = [track for value, track in ranked if value >= floor]
        feat = lambda track: _sequence_features(track, axes or {})
        chosen = journeys.continuation_choice(shortlist, journey, rng.randrange(2**32), feat,
            previous=feat(history[-1]) if history else None, position=max(0, len(history) - 1),
            span=ENERGY_ARC_SPAN)
    else:
        chosen = max(source, key=rank)
    return {**chosen, '_radio_rotation_slot': chosen['_radio_rotation']}


def choice_tier(tracks, decisions, *, breadth):
    tracks = [t for t in tracks if decisions[t['key']]['allowed']]
    if not tracks:
        return []
    if breadth == 1:
        contrast = max(decisions[t['key']]['contrast'] for t in tracks)
        tracks = [t for t in tracks if decisions[t['key']]['contrast'] == contrast]
    fit = [t for t in tracks if decisions[t['key']]['fits']]
    tracks = fit or tracks
    gap = max(decisions[t['key']]['artist_gap'] for t in tracks)
    return [t for t in tracks if decisions[t['key']]['artist_gap'] == gap]


def eligible_tier(model, eligible, history, target, genres, *, load_vectors=True, preference=None, spaced=False,
                 allow_any_intensity=False):
    eligible = list(eligible)
    allowed = [t for t in eligible if model._allowed(t) and genres.allows(t)
               and (allow_any_intensity or model.in_intensity_range(t))]
    if load_vectors:
        model._rotation_facts([*allowed, *history[-radio_rotation.WINDOW:]])
    model._artist_credits([*allowed, *history[-radio_rotation.ARTIST_GAP:]])
    if not spaced:
        allowed = radio_rotation.spaced(allowed, history) or allowed
    allowed = radio_rotation.prefer_other_artists(allowed, history)
    allowed = radio_rotation.source(allowed, history, model.tuning['comfort'])
    preference = radio_intensity.rested(preference, allowed, max(model.prepared_at, model.now_sampled_at))
    allowed = radio_intensity.narrow(allowed, preference)
    if genres.breadth == 1 and allowed:
        contrast = max(genres.contrast(t) for t in allowed)
        allowed = [t for t in allowed if genres.contrast(t) == contrast]
    if load_vectors:
        model._read_vectors([t['key'] for t in allowed])
    decisions = {t['key']: dict(allowed=True, contrast=genres.contrast(t),
        fits=model.fits(t, genres.current if genres.pinned else target), artist_gap=radio_rotation.artist_gap(t, history))
        for t in allowed}
    return choice_tier(allowed, decisions, breadth=genres.breadth)


def choose(model, eligible, history, target, feedback, genres, *, other_anchors=(), sequence=False,
            prefetched=False, preference=None, recurring=None, record_recurring=False, spaced=False,
            allow_any_intensity=False):
    eligible = eligible_tier(model, eligible, history, target, genres, load_vectors=not prefetched,
                             preference=preference, spaced=spaced, allow_any_intensity=allow_any_intensity)
    if not eligible:
        return None
    versions = model.version_policy()
    selection = VersionSelection(versions if isinstance(versions, dict) else None)
    values = {}

    def score(track):
        baseline = model._score(track, history, target, feedback, genres)
        projected = baseline
        if recurring is not None:
            from yt_playlist.rec import recurring_choices
            # Genre and family already shape which groups enter the offer.
            projected += recurring.score(recurring_choices.track_cues(track, model.axes), genre_only=False)
        if record_recurring:
            values[track['key']] = baseline, projected
        return projected

    track = select_next(eligible, history, comfort=model.tuning['comfort'],
        now=max(model.prepared_at, model.now_sampled_at),
        score=score,
        similarity=model.similarity, other_anchors=other_anchors, rng=model.rng,
        journey=model.tuning.get('journey') if sequence else None, axes=model.axes,
        draw_key=selection.draw_key if selection.memberships else None,
        intensity=preference is not None)
    if record_recurring and track is not None and track['key'] in values:
        baseline, projected = values[track['key']]
        return {**track, '_recurring_baseline': baseline, '_recurring_projected': projected}
    return track
