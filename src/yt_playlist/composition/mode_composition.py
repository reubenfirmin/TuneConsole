"""Run one ranking turn for explicit requests and after model preparation."""
from yt_playlist.library import mix_listening, personal_scores
from yt_playlist.rec import measurement, recording_ranking


def scheduled(store, now, *, checkpoint=None):
    measurement.maintain_storage(store, now)
    mix_listening.prepare(store, now)
    personal_scores.prepare(store, now)
    if checkpoint:
        checkpoint()
    return recording_ranking.run_batch(store, now)
