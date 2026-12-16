"""Resolve existing recording identities without mutating catalog state."""


def resolve_recording(conn, recording_id):
    seen = set()
    while recording_id not in seen:
        seen.add(recording_id)
        row = conn.execute('SELECT redirect_recording_id FROM recordings WHERE id=?', (recording_id,)).fetchone()
        if row is None or row[0] is None:
            return recording_id
        recording_id = row[0]
    raise ValueError('Cyclic recording redirects')


def delete_recording(conn, recording):
    """Retire an unreferenced catalog owner inside the caller's transaction."""
    from yt_playlist.repos import content_work, metadata_runtime_state, prepared_inputs, recommendation_invalidation
    row = conn.execute('SELECT musical_profile_version,identity_key FROM recordings WHERE id=?', (recording,)).fetchone()
    if row is None:
        return False
    from yt_playlist.core.sqlite import IntegrityError
    from yt_playlist.core.taste_settings import BASELINE, STATE_KEYS
    from yt_playlist.repos.state_document_files import TASTE
    if any(item['recording_id'] == recording for item in
           (TASTE.read(conn, STATE_KEYS[BASELINE]) or {}).get('entries', [])):
        raise IntegrityError('A saved taste comparison retains this recording')
    group, evidence = prepared_inputs.retire(conn, (recording,), notify=False)
    metadata_runtime_state.retire_conflicts(conn, recording=recording)
    conn.execute("DELETE FROM discovery_impressions WHERE kind='track' AND subject_id=?", (recording,))
    conn.execute('DELETE FROM recordings WHERE id=?', (recording,))
    if row[1] is not None:
        content_work.enqueue(conn, (row[1],))
    prepared_inputs.publish_changes(conn, group=group or row[0] is not None, evidence=evidence)
    recommendation_invalidation.queue_refresh(conn)
    return True


def redirect(conn, previous, target, source, evidence):
    if source is None or evidence is None:
        raise ValueError('A recording redirect requires its source and evidence')
    target = resolve_recording(conn, target)
    if target == previous:
        raise ValueError('Cyclic recording redirects')
    from yt_playlist.repos import prepared_inputs
    prepared_inputs.retire(conn, (previous,))
    conn.execute('DELETE FROM recording_embedding_files WHERE recording_id=? AND EXISTS '
                 '(SELECT 1 FROM recordings WHERE id=? AND redirect_recording_id IS NULL)', (previous, previous))
    from yt_playlist.repos.state_document_files import REDIRECTS
    changed = conn.execute('UPDATE recordings SET redirect_recording_id=? WHERE id=?', (target, previous)).rowcount
    if changed:
        REDIRECTS.write(conn, f'recording:{previous}', {'source': source, 'evidence': evidence})
    conn.execute('UPDATE recordings SET redirect_recording_id=? WHERE redirect_recording_id=?', (target, previous))


def resolve_key(conn, key, video_id=None):
    if video_id and video_id.strip():
        row = conn.execute('SELECT r.identity_key FROM track_sources y JOIN recordings r ON r.id=y.recording_id WHERE y.video_id=?', (video_id,)).fetchone()
        return row[0] if row else None
    row = conn.execute('SELECT id,redirect_recording_id FROM recordings WHERE identity_key=?', (key,)).fetchone()
    if row:
        if row[1] is None:
            return key
        rid = resolve_recording(conn, row[1])
        return conn.execute('SELECT identity_key FROM recordings WHERE id=?', (rid,)).fetchone()[0]
    rows = conn.execute('SELECT DISTINCT r.identity_key FROM recording_aliases a JOIN recordings r ON r.id=a.recording_id WHERE a.alias=?', (key,)).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def play_key(conn, key, video_id):
    resolved = resolve_key(conn, key, video_id)
    if resolved:
        return resolved
    if video_id and video_id.strip() and conn.execute('SELECT 1 FROM recordings WHERE identity_key=?', (key,)).fetchone():
        return '@unresolved-video:' + video_id
    return key
