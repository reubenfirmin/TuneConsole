"""SQL recording adapter for source-native metadata observations."""
import math

from yt_playlist.core.metadata_observations import (
    KINDS, MetadataObservation, SCHEMA, SCOPES, SubjectChanged,
)
from yt_playlist.repos import metadata_native


def record(conn, entry_id, provider, observations, *, run_id, now, expected_recording_id=None):
    """Append evidence within the caller's transaction; retries of a run are idempotent.

    The entry/recording is the lookup context. The observation's declared scope
    identifies what the source actually described, including artist/release tags.
    This never selects a typed field or replaces an explicit catalog correction.
    """
    if (not isinstance(provider, str) or not provider.strip()
            or not isinstance(run_id, str) or not run_id.strip()):
        raise ValueError('Observation provider and delivery ID are required')
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
        raise ValueError('Observation time must be finite')
    subject = conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry_id,)).fetchone()
    if subject is None:
        raise ValueError('Unknown observation catalog entry')
    if expected_recording_id is not None and subject[0] != expected_recording_id:
        raise SubjectChanged('Observation catalog subject changed during lookup')
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    metadata_native.record(conn, entry_id, provider, observations, run_id=run_id, now=now, recording_id=subject[0])
