"""Worker entry points for Vibe recording preparation."""
from yt_playlist.rec.vibe_recording_rules import *
from yt_playlist.rec.vibe_recording_rules import measured as measured_values, _measured
from yt_playlist.rec import acousticbrainz_vibe_preparation


def measurement_inputs():
    from yt_playlist.library.vibe_composition import prediction

    return prediction().capture().input_identity()


def due(store):
    return (store.vibe_predictions.pending() is not None
            or acousticbrainz_vibe_preparation.due(store)
            or store.vibe_predictions.measurement_refresh_needed(measurement_inputs()))


def step(store, batch=32):
    store.vibe_predictions.sync_measurement_identity(measurement_inputs())
    dispatched = store.vibe_predictions.fanout(batch)
    if acousticbrainz_vibe_preparation.step(store) or acousticbrainz_vibe_preparation.rescore(store, batch):
        return True
    return dispatched


def measured(inputs, sources, overrides, *, prediction=None):
    if prediction is None and inputs['samples']:
        from yt_playlist.library.vibe_composition import prediction as compose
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
    from yt_playlist.library.vibe_composition import recording_preparation
    return (yield from recording_preparation(reader).steps(rows, musical, source_inputs=source_inputs))
