"""Confidence in an inferred song score, from relevant evidence and agreement.

Evidence strength is the existing weighted song mass divided by that mass plus
the heuristic's confidence scale. Excerpts, artist overlap, subgenre and album already
affect those weights. Repeated copies of one recording must not add evidence.

Scores lie in [0, 1], so their largest possible variance is 1/4. Agreement is
one minus the observed fraction of that variance. More agreeing songs increase
confidence; conflicting scores reduce it, even when the average is well known.
This is a heuristic reliability score, not a calibrated probability of accuracy.
"""
import math

MAX_VARIANCE = .25


def confidence(strength, variance):
    if (type(strength) not in (int, float) or not math.isfinite(strength)
            or not 0 <= strength <= 1 or type(variance) not in (int, float)
            or not math.isfinite(variance) or variance < 0):
        return None
    return strength * max(0., 1 - variance / MAX_VARIANCE)


def fit_confidence(fit):
    # A measurement's saved output is known. Its excerpt coverage remains a
    # separate support value; it is not uncertainty about what the model said.
    if fit.get('source') == 'audio_measurement':
        return 1.
    if fit.get('source') in ('artist', 'artist_genre', 'genre'):
        return confidence(fit.get('support'), fit.get('variance'))
    # Historical Bayesian fits and provider mappings do not carry comparable
    # artist-evidence variance. Never turn their old support into confidence.
    return None


def ranking_score(fit):
    """Temper an uncertain score toward neutral, without excluding the song."""
    score = fit.get('score')
    if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1:
        return None
    certainty = fit_confidence(fit)
    return score if certainty is None or certainty == 1 else .5 + certainty * (score - .5)


def directional_score(fit, *, low=False):
    """Strength of evidence for a high or low score, without a confidence cutoff.

    A weak low prediction supplies little evidence of calmness; a measured low
    score supplies stronger evidence.
    Keep this selection weight separate from the stored, unadjusted score.
    """
    score = fit.get('score')
    if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1:
        return None
    certainty = fit_confidence(fit)
    return None if certainty is None else certainty * (1 - score if low else score)


def directional_sql(alias='fit', *, low=False):
    score = f'(1 - {alias}.score)' if low else f'{alias}.score'
    return f'({confidence_sql(alias)}) * {score}'


def confidence_sql(alias='fit'):
    """The same evidence confidence when selecting current database fits."""
    return (f"CASE WHEN {alias}.source='audio_measurement' THEN 1.0 "
            f"WHEN {alias}.source IN ('artist','artist_genre','genre') AND {alias}.variance>=0 THEN "
            f'{alias}.support * max(0., 1 - {alias}.variance / {MAX_VARIANCE}) ELSE NULL END')


def ranking_sql(alias='fit'):
    """The same ranking policy for live selection before metadata hydration."""
    return (f"CASE WHEN {alias}.source IN ('artist','artist_genre','genre') "
            f'AND {alias}.variance>=0 THEN '
            f'.5 + {alias}.support * max(0., 1 - {alias}.variance / {MAX_VARIANCE}) '
            f'* ({alias}.score - .5) ELSE {alias}.score END')
