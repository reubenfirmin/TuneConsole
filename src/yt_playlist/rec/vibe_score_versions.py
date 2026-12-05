"""Calculation and provenance identities for Vibe scoring and training."""
from yt_playlist.core.audio_vibe_contract import fit_family_prefix


def serving_prefix():
    from . import audio_vibe_prediction, musical_profiles

    return fit_family_prefix() + musical_profiles.VERSION + '/' + audio_vibe_prediction.VERSION + '/'


def measurement_version():
    return serving_prefix() + measurement_calculation()


def measurement_calculation():
    from . import audio_vibe_arc, audio_vibe_specialists, vibe_intensity

    return '/'.join((audio_vibe_arc.VERSION, vibe_intensity.VERSION,
                     audio_vibe_specialists.identity()))


