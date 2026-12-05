"""Read provider query inputs and reopen a retry when those inputs change."""
from yt_playlist.core.provider_queries import recording_mbid
from yt_playlist.repos.enrichment_sql import QUEUE_PROVIDER, QUEUED_VALUES, SET_QUEUED


def identity(conn, entry_id, field):
    if field == 'mb_recording_id':
        row = conn.execute('SELECT recording_id,mb_recording_id FROM catalog_tracks WHERE id=?',
                           (entry_id,)).fetchone()
        return (row[0], recording_mbid(row[1])) if row else None
    if field not in ('title', 'artist'):
        return None
    row = conn.execute('SELECT recording_id,title,artist FROM catalog_tracks WHERE id=?',
                       (entry_id,)).fetchone()
    return tuple(row) if row else None


def resume_changed(conn, entry_id, field, previous):
    """A changed query can run now; retain findings, attempts and unrelated retries.

    Metadata callers own the surrounding transaction. This changes admission only,
    and does not assert that a provider request has succeeded or established absence.
    """
    current = identity(conn, entry_id, field) if previous is not None else None
    if current is not None and current != previous:
        if field == 'mb_recording_id':
            if current[1]:
                queue(conn, current[0], 'wikidata')
            return
        conn.execute("UPDATE enrichment_provider_state SET failures=0,retry_at=0 "
                     "WHERE recording_id=? AND provider='lastfm' AND status='retry'",
                     (current[0],))


def queue(conn, recording, provider):
    conn.execute(QUEUE_PROVIDER + 'VALUES (?,?' + QUEUED_VALUES + ')' + SET_QUEUED +
                 ',failures=0,retry_at=0', (recording, provider))
