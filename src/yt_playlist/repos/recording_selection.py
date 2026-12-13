"""Recording facts needed before a mix chooses its playable YouTube sources."""
import sqlite3

from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.repos.worker_settings import read, save


READY = 'recording_mix_selection_ready'
MIX_RECORDING_INDEX = 'ix_recording_mix_inputs'
MARKED_MIX_SOURCE_INDEX = 'ix_track_sources_mix_context'
COLUMNS = {
    'effective_album': 'TEXT',
    'effective_duration_s': 'INTEGER',
    'effective_mb_year': 'TEXT',
    'has_playable_source': 'INTEGER NOT NULL DEFAULT 0',
}
PLAYABLE_SOURCE = 's.video_id IS NOT NULL AND s.effective_available IS NOT 0'
SOURCE_PREFERENCE = 's.library_origin IS NULL,s.id'
MIX_CONTEXT_ORDER = "CASE {source}.mix_context WHEN 'unmixed' THEN 0 WHEN 'mixed' THEN 2 ELSE 1 END"
PLAYBACK_SOURCE_ORDER = MIX_CONTEXT_ORDER.format(source='s') + ',' + SOURCE_PREFERENCE


def confirmed_exact_video_sql(recording):
    """Choose a reviewed, playable YouTube source for one canonical recording."""
    return f'''SELECT candidate.video_id FROM track_sources candidate
        JOIN recording_identifiers proof ON proof.input_video_id=candidate.video_id
        WHERE candidate.source_type='youtube' AND candidate.available IS NOT 0
          AND candidate.recording_id IN (
              SELECT id FROM recordings
              WHERE id={recording} OR redirect_recording_id={recording})
          AND proof.source IN ('user','audio_verified') AND proof.status='accepted'
          AND proof.review_disposition='confirmed'
          AND proof.id=(SELECT MAX(latest.id) FROM recording_identifiers latest
              WHERE latest.input_video_id=candidate.video_id
                AND latest.source IN ('user','audio_verified')
                AND latest.review_disposition IN ('confirmed','unlinked','undone'))
        ORDER BY candidate.playback_preferred DESC,proof.id DESC LIMIT 1'''


def _refresh(recordings):
    fields = ','.join(COLUMNS)
    return f'''UPDATE recordings SET ({fields})=(
        SELECT s.effective_album,s.effective_duration_s,s.effective_mb_year,s.id IS NOT NULL
        FROM (SELECT 1) LEFT JOIN track_sources s ON s.id=(
            SELECT s.id FROM track_sources s WHERE s.recording_id=recordings.id AND {PLAYABLE_SOURCE}
            ORDER BY {SOURCE_PREFERENCE} LIMIT 1
        )
    ) WHERE id IN ({recordings});'''


def refresh(conn, recordings):
    """Publish settled source facts only when the chosen values changed."""
    from yt_playlist.core.sql import chunked, in_placeholders
    fields = ','.join(COLUMNS)
    desired = 'f.effective_album,f.effective_duration_s,f.effective_mb_year,f.has_playable_source'
    for page in chunked(sorted(set(recordings) - {None})):
        conn.execute(f'''WITH facts AS MATERIALIZED (
            SELECT r.id,s.effective_album,s.effective_duration_s,s.effective_mb_year,
                   s.id IS NOT NULL AS has_playable_source
            FROM recordings r LEFT JOIN track_sources s ON s.id=(
                SELECT s.id FROM track_sources s WHERE s.recording_id=r.id AND {PLAYABLE_SOURCE}
                ORDER BY {SOURCE_PREFERENCE} LIMIT 1)
            WHERE r.id IN ({in_placeholders(page)})
        ) UPDATE recordings SET ({fields})=({desired}) FROM facts f
            WHERE recordings.id=f.id AND
            (recordings.effective_album,recordings.effective_duration_s,
             recordings.effective_mb_year,recordings.has_playable_source) IS NOT ({desired})''', page)


def ready(conn):
    return read(conn, READY) == '1'


@finalizer
def prepare(store):
    """Fill existing rows once. Interruption rolls back the fill and receipt together."""
    with store._lock:
        if ready(store.conn):
            return True
    try:
        with atomic_write(store, wait_seconds=0):
            conn = store.conn
            if not ready(conn):
                conn.execute(_refresh('SELECT id FROM recordings'))
                save(conn, READY, 1)
    except sqlite3.OperationalError as error:
        if getattr(error, 'sqlite_errorcode', 0) & 255 not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        return False
    return True
