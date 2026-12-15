"""Worker entry points for Vibe recording preparation."""
import time

from yt_playlist.rec.vibe_recording_rules import *
from yt_playlist.rec.vibe_recording_rules import measured as measured_values, _measured
from yt_playlist.rec import acousticbrainz_vibe_preparation


GROOM_INTERVAL = 6 * 3600


def _groom_due(store, now=None):
    now = time.monotonic() if now is None else now
    next_at = getattr(store, '_next_vibe_groom_at', None)
    if next_at is None:
        if store.prepared_content.has_pending():
            store._next_vibe_groom_at = now + GROOM_INTERVAL
            return False
        return True
    return now >= next_at


def due(store):
    return (store.vibe_predictions.pending() is not None
            or acousticbrainz_vibe_preparation.due(store)
            or _groom_due(store))


def step(store, batch=32):
    now = time.monotonic()
    if _groom_due(store, now):
        pending = store.vibe_predictions.pending()
        if not pending or pending['group_key'] != '*':
            store.vibe_predictions.queue(['*'])
        store._next_vibe_groom_at = now + GROOM_INTERVAL
    dispatched = store.vibe_predictions.fanout(batch)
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
