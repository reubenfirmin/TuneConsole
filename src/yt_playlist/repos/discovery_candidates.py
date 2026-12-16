"""Discovery candidate state on the catalog's recording and artist owners."""
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.repos import collection_recovery_epoch, recording_library, recommendation_invalidation
ARTIST_FIELDS = ('score', 'thumbnail', 'found_at', 'last_shown', 'first_shown', 'offered_count',
                 'unresolved_genre', 'genre_key', 'recovery_filename', 'recovery_digest', 'recovery_bytes')


def require_candidate_source(conn, recording_id, entry_id):
    if entry_id is not None and not conn.execute(
        'SELECT 1 FROM track_sources WHERE id=? AND recording_id=?',
        (entry_id, recording_id),
    ).fetchone():
        raise sqlite3.IntegrityError('Discovery representative belongs to another recording')


def track(conn, recording_id):
    return conn.execute('''
        SELECT id AS recording_id,discovery_entry_id AS entry_id,discovery_found_at AS found_at,
               discovery_first_shown AS first_shown,discovery_last_shown AS last_shown,
               discovery_offered_count AS offered_count
        FROM recordings WHERE id=? AND discovery_entry_id IS NOT NULL
    ''', (recording_id,)).fetchone()


def admit_track(conn, recording_id, entry_id, found_at, *, merge=False):
    before = conn.execute('SELECT discovery_entry_id FROM recordings WHERE id=?', (recording_id,)).fetchone()
    if before is not None and (before[0] is None or not merge):
        require_candidate_source(conn, recording_id, entry_id)
    if merge:
        conn.execute('''
            UPDATE recordings SET discovery_entry_id=coalesce(discovery_entry_id,?),
                discovery_found_at=min(coalesce(discovery_found_at,?),coalesce(?,discovery_found_at))
            WHERE id=?
        ''', (entry_id, found_at, found_at, recording_id))
    else:
        conn.execute('UPDATE recordings SET discovery_entry_id=?,discovery_found_at=? '
                     'WHERE id=? AND discovery_entry_id IS NULL', (entry_id, found_at, recording_id))
    after = conn.execute('SELECT discovery_entry_id FROM recordings WHERE id=?', (recording_id,)).fetchone()
    recording_library.refresh_discovery(conn, (recording_id,))
    if tuple(before or ()) != tuple(after or ()):
        recommendation_invalidation.recordings_changed(conn, (recording_id,))


CLEAR_TRACK = 'discovery_entry_id=NULL,discovery_found_at=NULL,' \
              'discovery_first_shown=NULL,discovery_last_shown=NULL,discovery_offered_count=0'


def clear_track(conn, recording_id):
    changed = conn.execute(f'UPDATE recordings SET {CLEAR_TRACK} WHERE id=? AND discovery_entry_id IS NOT NULL',
                           (recording_id,)).rowcount
    if changed:
        recording_library.refresh_discovery(conn, (recording_id,))
        recommendation_invalidation.recordings_changed(conn, (recording_id,))


CLEAR_ARTIST = 'discovery_candidate=0,' + ','.join(
    f'discovery_{field}=' + ('0' if field == 'offered_count' else 'NULL') for field in ARTIST_FIELDS)


def clear_artist(conn, artist_id):
    with collection_recovery_epoch.changing(conn, 'artists', 'id=?', (artist_id,)):
        return conn.execute(f'UPDATE artists SET {CLEAR_ARTIST} WHERE id=? AND discovery_candidate=1',
                            (artist_id,)).rowcount


def merge_artist(conn, previous, target, candidate):
    with collection_recovery_epoch.changing(conn, 'artists', 'id IN (?,?)', (previous, target)):
        conn.execute(f'UPDATE artists SET {CLEAR_ARTIST} WHERE id=? AND discovery_candidate=1', (previous,))
        fields = ','.join(f'discovery_{field}=?' for field in ARTIST_FIELDS)
        conn.execute(f'UPDATE artists SET discovery_candidate=1,{fields} WHERE id=?',
                     (*(candidate[field] for field in ARTIST_FIELDS), target))


def admit_artist(conn, artist_id, score, thumbnail, found_at, *, refresh_score=False):
    conn.execute('''
        UPDATE artists SET discovery_candidate=1,
            discovery_score=CASE WHEN discovery_candidate=0 OR ? THEN ? ELSE discovery_score END,
            discovery_found_at=CASE WHEN discovery_candidate=0 THEN ? ELSE discovery_found_at END,
            discovery_thumbnail=CASE WHEN discovery_candidate=0 THEN ?
                ELSE coalesce(nullif(?,''),discovery_thumbnail) END
        WHERE id=?
    ''', (refresh_score, score, found_at, thumbnail, thumbnail, artist_id))
