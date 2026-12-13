"""Read verified import coverage and remove contradicted observations."""
from yt_playlist.core.sql import chunked, in_placeholders
from yt_playlist.repos import recording_library, recommendation_invalidation


def verified_imports(conn):
    return conn.execute(
        "SELECT id,account_id,coverage_start,coverage_end FROM takeout_imports "
        "WHERE account_verified=1 AND complete=1 AND unparsed_dates=0 "
        "AND coverage_start IS NOT NULL AND coverage_end > coverage_start ORDER BY id").fetchall()


def phantom_rows(conn, account_id, lo, hi, *, tolerance):
    # Any exact event corroborates, regardless of its source. Unknown and independently observed
    # daily rows cannot be disproved by a YouTube export and must survive even without an event.
    return conn.execute(
        "SELECT o.*,o.first_observed_at AS captured_at FROM listening_observation_subjects o "
        "WHERE o.account_id=? AND o.source='ytm_history' AND o.precision='legacy_unknown' "
        "AND CAST(o.first_observed_at / 86400 AS INTEGER) BETWEEN ? AND ? "
        "AND NOT EXISTS (SELECT 1 FROM listening_observation_subjects other "
        "  WHERE other.account_id=o.account_id AND other.identity_key=o.identity_key "
        "  AND other.source<>'ytm_history' AND (other.day=o.day OR other.source_day=o.source_day)) "
        "AND NOT EXISTS (SELECT 1 FROM play_event_subjects pe "
        "  WHERE pe.account_id=o.account_id AND pe.identity_key=o.identity_key "
        "  AND ABS(CAST(pe.played_at / 86400 AS INTEGER) "
        "          - CAST(o.first_observed_at / 86400 AS INTEGER)) <= ?)",
        (account_id, lo, hi, tolerance)).fetchall()


def delete_observations(conn, identities):
    identities = list(identities)
    subjects = []
    for page in chunked(identities):
        subjects.extend(conn.execute('SELECT recording_id,unresolved_subject_key FROM listening_observations '
                                     f'WHERE id IN ({in_placeholders(page)})', page).fetchall())
    conn.executemany('DELETE FROM listening_observations WHERE id=?', [(identity,) for identity in identities])
    recording_library.refresh_listening(conn, subjects)
    if subjects:
        recommendation_invalidation.queue_refresh(conn)
