"""Discovery provenance and lifecycle evidence. Callers own transactions and the Store lock."""
from . import discovery_provenance as typed
from . import discovery_candidates as candidates


def retain_artist(conn, artist_id, source, score, account_id=None, *, import_key=None):
    return typed.retain_artist(conn,artist_id,typed.origin(conn,source,
        account_id=account_id,import_key=import_key),score)


def reconcile_artist_sources(conn, previous, target):
    return typed.reconcile_artist_sources(conn,previous,target)


def reconcile_artist(conn, previous, target, *, source):
    """Fold scan/candidate lifecycles and preserve distinct visible offers."""
    return typed.reconcile_artist(conn,previous,target,source=source)



def source_identity(token):
    for kind in ('radio', 'genre', 'artist'):
        if token.startswith(kind + ':'):
            return kind, token[len(kind) + 1:]
    return 'album', token


def retain(conn, recording_id, token, video_id, now, *, first_found_at=None):
    return typed.retain(conn,recording_id,typed.origin(conn,token),video_id,now,
        first_found_at=now if first_found_at is None else first_found_at)


def prepare_reassociation(conn, video_id, previous):
    """Release a representative before moving its entry; preserve recording-level counters."""
    member = candidates.track(conn, previous)
    remaining = conn.execute('SELECT MIN(id) FROM track_sources WHERE recording_id=? AND video_id IS NOT ?',
                             (previous,video_id)).fetchone()[0]
    if member:
        if remaining is None:
            candidates.clear_track(conn, previous)
        elif conn.execute('SELECT video_id FROM track_sources WHERE id=?', (member['entry_id'],)).fetchone()[0] == video_id:
            replace_representative(conn, previous, remaining)
    return member, remaining


def replace_representative(conn, recording, entry):
    from yt_playlist.repos import recommendation_invalidation, recording_library
    candidates.require_candidate_source(conn, recording, entry)
    if conn.execute('UPDATE recordings SET discovery_entry_id=? WHERE id=? AND discovery_entry_id IS NOT ?',
                    (entry, recording, entry)).rowcount:
        recording_library.refresh_discovery(conn, (recording,))
        recommendation_invalidation.recordings_changed(conn, (recording,))
