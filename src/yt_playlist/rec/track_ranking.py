"""Score canonical recordings once, independently of retrieval and group allocation."""
from dataclasses import dataclass
from math import log, tanh

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE
from yt_playlist.library.listening_evidence import directed_inputs
from yt_playlist.rec import forecast_inputs, listener_forecasts, rec_params, score_weights, transient
from yt_playlist.rec.listener_calibration import OUTCOMES
from yt_playlist.rec.transient_math import decay_weight


@dataclass(frozen=True, slots=True)
class Evidence:
    subjects: tuple
    forecasts: tuple
    plays: int
    views: int


def _evidence(key, artist, release, dimensions, predict, imported_days):
    subjects = []
    for level, identity in zip(forecast_inputs.LEVELS, (key, artist, release), strict=True):
        if not identity:
            continue
        affinity, appetite, fatigue, familiar = (model[level].get(identity, {}) for model in dimensions)
        if affinity.get('score') or appetite.get('score') or fatigue.get('score') or familiar.get('plays'):
            subjects.append((level, identity, affinity.get('score', 0.), appetite.get('score', 0.),
                             fatigue.get('score', 0.)))
    heard = dimensions[3]['recording'].get(key, {})
    views = heard.get('views', 0) + heard.get('device_views', 0)
    if not subjects and not views and not imported_days:
        return None
    # An intercept alone cannot distinguish an unknown candidate. Visible offers
    # only enter the freshness term. The forecast already accounts for reliability.
    responses = predict(key, artist, release, 'generated') if subjects else {}
    forecasts = tuple((name, row['probability'], row['baseline']) for name, row in responses.items())
    return Evidence(tuple(subjects), forecasts, heard.get('plays', imported_days), views)


def _components(evidence, weights):
    affinity = appetite = fatigue = predicted = exposure = 0.
    if evidence:
        for level, _, lasting, current, pressure in evidence.subjects:
            scope = 1. if level == 'recording' else weights[level]
            affinity += scope * lasting
            appetite += scope * current
            fatigue += scope * pressure
        predicted = sum(weights[name] * (probability - baseline)
                        for name, probability, baseline in evidence.forecasts)
        count = evidence.plays + evidence.views
        exposure = count / (1 + count)
    return (affinity * weights['affinity'], appetite * weights['appetite'],
            -fatigue * weights['fatigue'], predicted, exposure)


def _score(value, multiplier):
    # Apply steering before bounding so "more" also improves a below-neutral score.
    return tanh(value + log(multiplier)) if multiplier > 0 else -1.


def _steering(reader, now, candidates, weight):
    """Apply one recent direction per addressed recording, without spreading it to neighbors."""
    events, _, _ = directed_inputs(reader, now, transient.recent_cutoff(reader, now))
    latest = {}
    for at, direction, keys in events:  # newest first
        for key in keys:
            if key in candidates:
                latest.setdefault(key, (at, direction))
    for row in transient.recent_feedback(reader, now):
        key, at = row['item_key'], row['created_at']
        if (row['surface'] == 'for_you' and not row['scope'] and key in candidates
                and row['kind'] in ('more', 'less') and (key not in latest or at >= latest[key][0])):
            latest[key] = (at, 1 if row['kind'] == 'more' else -1)
    half = rec_params.get_param(reader, 'mood_halflife_d')
    return {key: direction * weight * decay_weight(now - at, half)
            for key, (at, direction) in latest.items()}


@dataclass(frozen=True)
class TrackRanking:
    scores: dict
    explore: dict
    evidence: dict
    feedback: dict
    weights: dict
    axis_state: dict | None
    axis_centers: dict | None
    axis_cap: float
    top_order: tuple
    expires_at: float | None

    def traces(self, store, keys, goal='wheelhouse'):
        """Expand only requested decisions, including eligible runners-up."""
        wanted = [k for k in dict.fromkeys(keys) if k in self.scores]
        axes = score_weights.axis_details_for_subset(store, wanted, self.axis_state, self.axis_centers)
        result = {}
        for key in wanted:
            axis = axes.get(key, {})
            product = axis.get('raw_product', 1.)
            evidence = self.evidence.get(key)
            lasting, current, pressure, predicted, exposure = _components(evidence, self.weights)
            current += self.feedback.get(key, 0.)
            freshness = -exposure * self.weights[goal]
            combined = lasting + current + pressure + predicted + freshness
            responses = {name: dict(probability=p, baseline=b, contribution=(p-b)*self.weights[name])
                         for name, p, b in evidence.forecasts} if evidence else {}
            result[key] = dict(
                goal=goal, durable=lasting, transient_delta=current, feedback=self.feedback.get(key, 0.),
                fatigue=pressure, predictions=responses,
                predicted=predicted, freshness=freshness, plays=evidence.plays if evidence else 0,
                views=evidence.views if evidence else 0, subjects=evidence.subjects if evidence else (),
                combined=combined, rank_base=tanh(combined), contexts=[], session_delta=0., now_delta=0.,
                audio_delta=0., axes=axis.get('axes', {}), breadth=axis.get('breadth', 1.),
                axis_labels=dict(genre=axis.get('genre'), era=axis.get('era'), artist=axis.get('artist'),
                                 popularity=axis.get('popularity_band')),
                metadata_present=axis.get('metadata_present', {}), axis_product=product,
                axis_applied=min(product, self.axis_cap), axis_cap=self.axis_cap,
                final=(self.scores if goal == 'wheelhouse' else self.explore)[key])
        return result


def prepare(reader, now):
    account = next((row.id for row in reader.accounts.get_accounts() if row.is_master), None)
    candidates = reader.memoized_read(('listener-subjects',), reader.rec_query.listener_subjects)
    weights = {name.removeprefix('track_rank_'): value for name, value in rec_params.get_params(
        reader, ('track_rank_' + name for name, *_ in rec_params.TRACK_WEIGHTS)).items()}
    for name in OUTCOMES:
        if name in ('early', 'late', 'skull', 'pause'):
            weights[name] *= -1
    evidence = {}
    expires = None
    if account is not None:
        document = reader.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
        # Before the first listening publication, imported listening dates can
        # establish exposure only. Never use them to predict a response.
        imported = {} if document.get('current') else reader.history.listening_day_counts(account)
        dimensions = forecast_inputs.listener_dimensions(reader, account, now, document)
        predict = listener_forecasts.response_forecasts(reader, account, now, publication=document,
                                                       dimensions=dimensions)
        expires = min((row['refresh_at'] for model in dimensions[1:3] for subjects in model.values()
                       for row in subjects.values() if row['refresh_at'] > now), default=None)
        for key, (artist, release) in candidates.items():
            check_cancellable_work()
            facts = _evidence(key, artist, release, dimensions, predict, imported.get(key, 0))
            if facts:
                evidence[key] = facts
    feedback = _steering(reader, now, candidates, weights['appetite'])
    inputs = score_weights._axis_inputs(reader, candidates, now, controls_only=True)
    cap = rec_params.get_param(reader, 'axis_weight_cap')
    state = centers = None
    multipliers = {}
    if inputs:
        multipliers, centers = score_weights._compute_axis_weights(inputs, with_centers=True)
        state = score_weights._axis_state(inputs)
    scores, explore = {}, {}
    for key in candidates:
        lasting, current, pressure, predicted, exposure = _components(evidence.get(key), weights)
        base = lasting + (current + feedback.get(key, 0.)) + pressure + predicted
        control = min(cap, multipliers.get(key, 1.))
        scores[key] = _score(base - weights['wheelhouse'] * exposure, control)
        explore[key] = _score(base - weights['explore'] * exposure, control)
    order = tuple(sorted(scores, key=lambda k: (-scores[k], k)))
    return TrackRanking(scores, explore, evidence, feedback, weights, state, centers, cap, order, expires)
