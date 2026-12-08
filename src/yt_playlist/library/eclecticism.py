"""Capture and prepare the current listener's eclecticism reading through shared owners."""
import hashlib
from uuid import uuid4

from yt_playlist.controllers.model_health import ModelHealth
from yt_playlist.rec import eclecticism, summary_inputs

SURFACE = 'eclecticism'
VERSION = 1
PROCESS = uuid4().hex


def _read(store, now):
    likes = store.listening_analytics.eclecticism_likes(now)
    plays = store.history.listening_window_plays(now-eclecticism.YEAR_S, now)
    # A common corpus defines musical ranks for all taste comparisons. Reading
    # only the selected layer would stretch even a narrow taste to full range.
    metadata = store.listening_analytics.eclecticism_catalog()
    # Apply Library-plus-Discovery scope before reading any musical feature.
    profiles = store.musical_profiles.by_keys(list(metadata))
    events = store.listening_analytics.eclecticism_player(now-eclecticism.YEAR_S-5, now)
    listening, evidence = eclecticism.listening_weights(plays, events, now,
        zone=store.settings.get_setting('listening_timezone'),
        durations={key: row['duration'] for key, row in metadata.items()})
    return eclecticism.calculate(likes, listening,
        {key: row['genre'] for key, row in metadata.items()}, profiles, evidence=evidence)


def read(store, now):
    if not getattr(store, '_read_only', False) and not store._lock.held_by_current_thread:
        with store.read_view() as reader:
            return _read(reader, now)
    return _read(store, now)


def empty_reading():
    return eclecticism.calculate([], {}, {}, {})


def input_key(store, now):
    owner = getattr(store, '_evidence_source', store)
    revisions = summary_inputs.inputs(owner, SURFACE, now)[:-1]
    return hashlib.sha256(repr((VERSION, PROCESS, revisions)).encode()).hexdigest()


def calculate(reader, now, stamp):
    return {
        'version': VERSION,
        'inputs': stamp,
        'built_at': now,
        'reading': _read(reader, now),
    }


def prepare(store, now):
    return ModelHealth(
        snapshot=store.read_snapshot,
        input_key=lambda at: input_key(store, at),
        calculate=calculate,
        reports=store.rec_proposals,
        surface=SURFACE,
    ).prepare(now)


def view(store, now, *, background_enabled=False, on_stale=None):
    """Read the prepared eclecticism report for Taste profile requests.

    When background preparation is active, profile requests never perform
    synchronous full-year aggregation or pairwise fingerprint calculation; they
    serve the latest prepared report (or the empty shape before first run) and
    request a background refresh when inputs have moved ahead.
    """
    report = store.rec_proposals.get_proposals(SURFACE)
    valid = (isinstance(report, dict) and report.get('version') == VERSION
             and isinstance(report.get('reading'), dict))
    if valid and report.get('inputs') == input_key(store, now):
        return report['reading']
    if background_enabled:
        if on_stale is not None:
            on_stale()
        return report['reading'] if valid else empty_reading()
    return read(store, now)
