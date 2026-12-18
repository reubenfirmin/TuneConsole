"""Small consumer views of prepared profiles, shared by radio and mixes.

No inference, provider request or candidate-pool normalization happens here.
The exact profile version and digest travel with each served recording.
"""
from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.rec import musical_profiles, vibe_intensity

VERSION = musical_profiles.VERSION


def compact(profile, *, provenance=True):
    if not profile or profile.get('schema') != 1:
        return None
    vibes = profile.get('vibes') or {}
    if not provenance:
        return {'dimensions': profile['dimensions'], 'vibes': vibes}
    return {'version': profile['version'], 'digest': musical_profiles.digest(profile),
            'dimensions': {name: {key: value for key, value in dimension.items()
                                  if key in ('value', 'support', 'override', 'conflict')}
                           for name, dimension in profile['dimensions'].items()},
            'vibes': vibes, 'reliability': 'uncalibrated'}


def load(store, keys):
    keys = list(dict.fromkeys(keys))
    if not keys:
        return {}
    check_cancellable_work()
    profiles = {}
    for page in store.musical_profiles.profile_pages(keys):
        check_cancellable_work()
        profiles.update((key, compact(profile)) for key, profile in page.items())
    return profiles


def dimension(item, name):
    return musical_profiles.dimension(item.get('musical') or {}, name)


def _intensity_fit(item):
    """Select the same usable learned input for scoring and served provenance."""
    vibes = (item.get('musical') or {}).get('vibes') or {}
    fits = vibes.get('intensity_fits') or {}
    combined = vibe_intensity.ensemble(fits)
    return (combined['selected'], combined) if combined else None


def intensity_evidence(item):
    """Momentum or force can make a song intense, including slow heavy music."""
    chosen = _intensity_fit(item)
    if chosen is not None:
        _name, fit = chosen
        return fit['score'], fit.get('support', 0)
    return None, 0


def intensity(item):
    value, _support = intensity_evidence(item)
    return .5 if value is None else value


def intensity_confidence(item):
    """Reliability of the same specialist axis that supplied intensity."""
    from yt_playlist.core.vibe_confidence import fit_confidence

    chosen = _intensity_fit(item)
    if chosen is None:
        return None
    combined = chosen[1]
    return fit_confidence(combined['components'][combined['selected']])


def chill_evidence(item):
    """Balance Relax against activation and force, using each signal's confidence."""
    from yt_playlist.core.vibe_confidence import directional_score

    vibes = (item.get('musical') or {}).get('vibes') or {}
    relax = (vibes.get('fits') or {}).get('relax') or {}
    positive = directional_score(relax) if vibe_intensity.usable(relax) else None
    chosen = _intensity_fit(item)
    lows = ([directional_score(fit, low=True) for fit in chosen[1]['components'].values()]
            if chosen is not None else [])
    # Every known activation/force axis must support the negative claim. A
    # missing axis is absent evidence; an axis with unknown confidence cannot
    # lend certainty to a low score.
    negative = min(lows) if lows and all(value is not None for value in lows) else None
    available = [value for value in (positive, negative) if value is not None]
    return sum(available) / len(available) if available else None


def provenance(item):
    """Freeze the actual input, keeping missing evidence distinct from neutral scoring."""
    profile = item.get('musical') or {}
    chosen = _intensity_fit(item)
    if chosen is None:
        value, support, name, source = None, 0, None, None
    else:
        name, fit = chosen
        value, support, source = fit['score'], fit.get('support', 0), fit.get('source')
    return {'musical_policy': VERSION, 'musical_version': profile.get('version'),
            'musical_digest': profile.get('digest'), 'intensity': value, 'intensity_support': support,
            'intensity_source': source, 'intensity_vibe': name,
            'intensity_ensemble': chosen[1] if chosen is not None else None}


def arc_energies(keys, profiles):
    """Intensity-axis journeys use the same prepared dimension as Chill to Full on."""
    return {key: intensity({'musical': profiles.get(key)}) for key in keys}
