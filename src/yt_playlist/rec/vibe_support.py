"""Evidence required for a prepared Vibe fit to count toward menu readiness."""
import math



def supported(track, preset):
    profile = track.get('musical') or {}
    vibes = profile.get('vibes') or {}
    fit = (vibes.get('fits') or {}).get(preset) or {}
    support, score = fit.get('support'), fit.get('score')
    return (fit.get('source') not in (None, 'heuristic')
            and type(support) in (int, float) and math.isfinite(support) and support > 0
            and type(score) in (int, float) and math.isfinite(score) and 0 <= score <= 1)
