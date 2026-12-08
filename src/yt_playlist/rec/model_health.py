"""Budgeted worker preparation for Model Health's historical diagnostics."""
import hashlib
from uuid import uuid4

from yt_playlist.controllers.model_health import ModelHealth
from yt_playlist.rec import embedding_vectors, eval_recs, summary_inputs

SURFACE = 'model_health'
VERSION = 2
PROCESS = uuid4().hex
SECONDS = 20
MEMORY_BYTES = 256 * 1024 * 1024
MAX_TARGETS = 250


def input_key(store, now):
    # The process token makes a reopened cache explicitly last-good until this
    # connection's revision counters have been checked by its worker.
    revisions = summary_inputs.inputs(store, SURFACE, now)[:-1]
    return hashlib.sha256(repr((VERSION, PROCESS, revisions)).encode()).hexdigest()


def prepare(store, now):
    def capture_destination(reader):
        return reader.conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0]

    def destination_valid(captured_plays):
        return store.conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0] >= captured_plays

    return ModelHealth(snapshot=store.read_snapshot, input_key=lambda at: input_key(store, at),
        calculate=calculate, reports=store.rec_proposals, surface=SURFACE,
        capture_destination=capture_destination, destination_valid=destination_valid).prepare(now)


def calculate(reader, now, stamp):
    """Coordinate diagnostic input capture from the controller's coherent reader."""
    holdout = eval_recs.best_holdout(reader)
    inputs = (embedding_vectors.load_vectors(reader), reader.rec_query.track_content(),
              reader.rec_query.track_audio_features())
    return {'version': VERSION, 'inputs': stamp, 'built_at': now,
            'holdout_days': holdout, 'recall': eval_recs.recall_at_k(reader, k=20),
            'proj': eval_recs.projection_recall(reader, k=20, inputs=inputs, max_targets=MAX_TARGETS),
            'temporal': eval_recs.rolling_temporal_recall(
                reader, holdout_days=holdout, k=20, memory_bytes=MEMORY_BYTES)}


def view(store, now, *, failed=False):
    report = store.rec_proposals.get_proposals(SURFACE)
    if not report or report.get('version') != VERSION:
        return {'health_pending': True, 'health_ready': False, 'health_failed': failed}
    pending = report.get('inputs') != input_key(store, now)
    return {**report, 'health_ready': True, 'health_pending': pending, 'health_failed': pending and failed}
