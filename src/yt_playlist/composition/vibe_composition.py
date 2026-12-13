"""Bind Vibe prediction and recording preparation to their data sources."""

from yt_playlist.controllers.vibe_prediction import configured

def recording_preparation(reader):
    from yt_playlist.controllers.vibe_recording_preparation import RecordingPreparation
    from yt_playlist.rec import acousticbrainz_vibes
    from yt_playlist.rec import vibe_heuristic

    def evidence(vibes, artists):
        return vibe_heuristic.evidence_indexes(reader, vibes, artists)

    return RecordingPreparation(reader.vibe_predictions, reader.musical_profiles, reader.genres,
        prediction=lambda: prediction().capture(),
        evidence=evidence,
        acousticbrainz_model=lambda: acousticbrainz_vibes.coefficients(
            acousticbrainz_vibes.saved_model(reader.vibe_predictions.acousticbrainz_model())))


def prediction():
    return configured()


def audio_capture(store, *, now, choices):
    from yt_playlist.controllers.audio_capture import AudioCapture
    from yt_playlist.core.features import audio_vibes_enabled
    from yt_playlist.rec import audio_vibe_prediction

    def predict(samples, **options):
        return store.vibe_predictions.categorize(audio_vibe_prediction.predict(samples, **options))

    return AudioCapture(store.audio_vibes, publication=store._connection_lock,
                        enabled=audio_vibes_enabled, now=now, choices=choices, predict=predict)
