"""Worker entry points for Vibe recording preparation."""
import time

from yt_playlist.rec.vibe_recording_rules import *
from yt_playlist.rec.vibe_recording_rules import measured as measured_values, _measured
from yt_playlist.rec import acousticbrainz_vibe_preparation


GROOM_INTERVAL = 15 * 60


def due(store):
    return (store.vibe_predictions.pending() is not None
            or bool(store.vibe_predictions.labeled())
            or store.vibe_predictions.label_cleanup_due()
            or acousticbrainz_vibe_preparation.due(store)
            or time.monotonic() >= getattr(store, '_next_vibe_groom_at', 0))


def step(store, batch=32):
    now = time.monotonic()
    if now >= getattr(store, '_next_vibe_groom_at', 0):
        store.vibe_predictions.queue(['*'])
        store._next_vibe_groom_at = now + GROOM_INTERVAL
    dispatched = store.vibe_predictions.reprocess_labeled(batch)
    dispatched = store.vibe_predictions.fanout(batch) or dispatched
    dispatched = bool(store.vibe_predictions.retire_labels(batch)) or dispatched
    if acousticbrainz_vibe_preparation.step(store) or acousticbrainz_vibe_preparation.rescore(store, batch):
        return True
    return dispatched


def measured(inputs, sources, overrides, *, prediction=None):
    if prediction is None and inputs['samples']:
        from yt_playlist.composition.vibe_composition import prediction as compose
        prediction = compose().capture()
    return measured_values(inputs, sources, overrides, prediction=prediction)


def recordings(reader, rows, musical, *, source_inputs=None):
    work = recording_steps(reader, rows, musical, source_inputs=source_inputs)
    while True:
        try:
            next(work)
        except StopIteration as completed:
            return completed.value


def recording_steps(reader, rows, musical, *, source_inputs=None):
    from yt_playlist.composition.vibe_composition import recording_preparation
    return (yield from recording_preparation(reader).steps(rows, musical, source_inputs=source_inputs))
