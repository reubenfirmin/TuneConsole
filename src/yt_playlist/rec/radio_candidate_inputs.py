"""Capture coherent prepared input snapshots for On Air."""
from contextlib import nullcontext
from yt_playlist.rec import embedding_vectors as vectors, group_viz


def prepared_inputs(store, *, prepared, blocked=(), muted=(), comfort=.5, capture=None):
    """Read the model and current lists together for this planning pass."""
    owned = (getattr(store, '_read_only', False)
             or getattr(store._lock, 'held_by_current_thread', False))
    with (nullcontext(store) if owned else store.read_view(pinned=True, seconds=None)) as reader:
        if capture is not None:
            blocked, muted = capture(reader)
        generation = reader.rec_model.recording_state().generation
        encoding_model = reader.rec_model.recording_encoder()
        space = vectors.content_space_id(reader, snapshot={'model': encoding_model})
        head = group_viz.prepared(reader, shared=True)
        modes = {group['group_id']: {**group, 'label': group['name']}
                 for group in (head or {}).get('groups', ())}
        bundles = prepared.capture_inputs(reader, modes, blocked, muted, comfort)
    return generation, encoding_model, space, modes, {**bundles, '_group_head': head}
