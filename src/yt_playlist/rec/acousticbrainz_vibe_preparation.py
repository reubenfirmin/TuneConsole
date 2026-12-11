"""Refit the listener's AcousticBrainz adjustment on the preparation worker."""
import json
import time
from itertools import groupby

from yt_playlist.rec import acousticbrainz_vibes as model


def _checked(raw, now):
    state = model.saved_model(raw)
    return state, now < state.get('checked_at', float('-inf')) + model.INTERVAL


def due(store):
    return not _checked(store.vibe_predictions.acousticbrainz_model(), time.time())[1]


def step(store):
    now = time.time()
    raw = store.vibe_predictions.acousticbrainz_model()
    if _checked(raw, now)[1]:
        return False
    with store.read_snapshot() as captured:
        reader = captured.store
        raw = reader.vibe_predictions.acousticbrainz_model()
        previous, checked = _checked(raw, now)
        if checked:
            return False
        rows = reader.vibe_predictions.acousticbrainz_training_rows()
        revision = model.fingerprint(rows)
        active = model.coefficients(previous)
        coefficients = active
        if revision != previous.get('inputs'):
            examples = {}
            for recording, classifiers, vibe, score, support in rows:
                if recording not in examples:
                    examples[recording] = (json.loads(classifiers), {})
                examples[recording][1][vibe] = score, support
            coefficients = model.adjusted(model.bundled(), list(examples.values()))
        state = json.dumps({'seed': model.bundled()['identity'], 'checked_at': now,
                            'inputs': revision, 'coefficients': coefficients},
                           sort_keys=True, separators=(',', ':'), allow_nan=False)
        # A competing model publication must win. Other evidence changes belong
        # to the next day, as the stored digest describes this snapshot exactly.
        installed = False

        def publish():
            nonlocal installed
            installed = store.vibe_predictions.install_acousticbrainz_model(
                raw, state, refresh=coefficients != active)

        return captured.publish_ordered(publish, validate_inputs=False) and installed


def rescore(store, limit):
    if store.vibe_predictions.acousticbrainz_pending() is None:
        return False
    with store.read_snapshot() as captured:
        reader = captured.store
        pending = reader.vibe_predictions.acousticbrainz_pending()
        if pending is None:
            return False
        raw = reader.vibe_predictions.acousticbrainz_model()
        coefficients = model.coefficients(model.saved_model(raw))
        rows = reader.vibe_predictions.acousticbrainz_estimate_page(pending['cursor'], limit)
        updates, sources, count, last = [], {}, 0, None
        for (recording, source_key, mbid, classifiers), fits in groupby(
                rows, key=lambda row: (row['recording_id'], row['source_key'], row['mbid'], row['classifiers'])):
            count += 1
            last = recording
            sources[recording] = (source_key, mbid, classifiers)
            fits = list(fits)
            saved = {fit['vibe']: fit['score'] for fit in fits}
            labeled = {fit['vibe'] for fit in fits if fit['labeled']}
            scores = model.score(json.loads(classifiers), {vibe: coefficients[vibe] for vibe in saved})
            updates.extend((score, recording, vibe) for vibe, score in scores.items()
                           if score != saved[vibe] or vibe in labeled)
        cursor = str(last) if count == limit else None
        published = False

        def publish():
            nonlocal published
            published = store.vibe_predictions.publish_acousticbrainz_page(
                updates, cursor,
                expected_model=raw,
                expected_revision=pending['revision'],
                expected_cursor=pending['cursor'],
                expected_sources=sources,
            )

        # Publish valid rescored pages even when unrelated metadata or listens arrive;
        # newer models, pending-cursor resets, and changed/removed recordings are checked concretely.
        return captured.publish_ordered(publish, validate_inputs=False) and published
