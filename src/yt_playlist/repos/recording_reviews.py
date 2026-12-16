"""MusicBrainz reference evidence, source confirmations, corrections and review history."""
from uuid import uuid4

from yt_playlist.core.sql import chunked, fetch_in_chunks, in_placeholders
from yt_playlist.repos import recording_versions
from yt_playlist.repos.catalog_keys import resolve_recording


# Persisted association-history identifier; retain its installed spelling.
SOURCE_REVIEW_ORIGIN = 'musicbrainz_upload_review'
RECORDING_REFERENCE_CONFLICT = 'An existing recording reference conflicts with this lookup.'


def musicbrainz_references(conn, entity, references=None, work_ids=None):
    target = 'work_id' if entity == 'work' else 'COALESCE(r.redirect_recording_id,r.id)'
    if references is not None and not references:
        return {}
    if work_ids is not None and not work_ids:
        return {}
    base_sql = f'''
        SELECT i.value,MIN({target})
        FROM recording_identifiers i JOIN recordings r ON r.id=i.recording_id
        WHERE i.scheme='musicbrainz' AND i.entity_type=? AND i.status IN ('accepted','conflicting')
          {{restriction}}
        GROUP BY i.value
        HAVING MIN(i.status)='accepted' AND MAX(i.status)='accepted'
           AND COUNT(DISTINCT {target})=1
    '''
    if work_ids is not None:
        work_refs = {
            row[0] for row in fetch_in_chunks(
                conn,
                "SELECT DISTINCT value FROM recording_identifiers "
                "WHERE scheme='musicbrainz' AND entity_type='work' AND work_id IN ({})",
                list(work_ids),
            )
        }
        references = work_refs if references is None else (set(references) & work_refs)
        if not references:
            return {}
    if references is None:
        return dict(conn.execute(base_sql.format(restriction=''), (entity,)))
    result = {}
    for batch in chunked(list(references)):
        result.update(conn.execute(
            base_sql.format(restriction=f'AND i.value IN ({in_placeholders(batch)})'),
            (entity, *batch),
        ))
    return result


def exact_musicbrainz_sources(conn, field, values):
    values = list(values)
    if not values:
        return []
    rows = fetch_in_chunks(conn, f'''
        SELECT DISTINCT i.input_video_id,i.value,COALESCE(r.redirect_recording_id,r.id) AS target
        FROM recording_identifiers i
        JOIN recordings origin ON origin.id=i.recording_id
        JOIN track_sources s ON s.video_id=i.input_video_id
        JOIN recordings r ON r.id=s.recording_id
        WHERE i.scheme='musicbrainz' AND i.entity_type='recording' AND i.status='accepted'
          AND i.source IN ('user','audio_verified') AND i.{field} IN ({{}})
          AND COALESCE(origin.redirect_recording_id,origin.id)=COALESCE(r.redirect_recording_id,r.id)
          AND NOT EXISTS (
            SELECT 1 FROM recording_identifiers other
            JOIN recordings subject ON subject.id=other.recording_id
            WHERE other.scheme='musicbrainz' AND other.entity_type='recording'
              AND other.status IN ('accepted','conflicting') AND other.value<>i.value
              AND COALESCE(subject.redirect_recording_id,subject.id)=COALESCE(r.redirect_recording_id,r.id)
          )
    ''', values)
    if not rows:
        return []
    confirmed = musicbrainz_references(conn, 'recording', {row['value'] for row in rows})
    return [row for row in rows if confirmed.get(row['value']) == row['target']]


def musicbrainz_recordings_for_videos(conn, videos):
    return {video: reference for video, reference, _ in exact_musicbrainz_sources(conn, 'input_video_id', videos)}


def musicbrainz_targets_for_sources(conn, references):
    """Return recording targets backed by a confirmed, exact YouTube source reference."""
    return {reference: target for _, reference, target in exact_musicbrainz_sources(conn, 'value', references)}


def available_musicbrainz_sources(conn, references):
    exact = {row['input_video_id']: row['value']
             for row in exact_musicbrainz_sources(conn, 'value', references)}
    if not exact:
        return {}
    rows = fetch_in_chunks(
        conn,
        'SELECT id,video_id,playback_preferred FROM track_sources '
        'WHERE video_id IN ({}) AND effective_available IS NOT 0',
        list(exact),
    )
    rows.sort(key=lambda row: (-(row['playback_preferred'] or 0), row['id']))
    preferred = {}
    for row in rows:
        preferred.setdefault(exact[row['video_id']], (row['id'], row['video_id']))
    return preferred


def musicbrainz_sources(conn, recording_reference, work_reference):
    sources = exact_musicbrainz_sources(conn, 'value', (recording_reference,))
    exact = sources[0]['target'] if sources else None
    work = (musicbrainz_references(conn, 'work', (work_reference,)).get(work_reference)
            if work_reference else None)
    group = f'work:{work}'
    keys = ([key for key, groups in recording_versions.group_memberships(conn, only_groups=(group,))[0].items()
             if group in groups] if work else [])
    versions = [{**row, 'same_recording': False}
                for row in recording_versions.member_tracks(conn, keys) if row['video_id'] and row['id'] != exact]
    if sources:
        source_rows = fetch_in_chunks(
            conn,
            'SELECT t.id,t.title,t.artist,t.video_id,1 AS same_recording FROM catalog_tracks t '
            'WHERE t.video_id IN ({}) ORDER BY t.id',
            [row['input_video_id'] for row in sources],
        )
        source_rows.sort(key=lambda row: row['id'])
        versions.extend(dict(row) for row in source_rows)
    return versions


def source_recording_reviews(conn, video):
    return [dict(row) for row in conn.execute('''
        SELECT id,recording_id,value,source,COALESCE(review_disposition,'confirmed') AS disposition
        FROM recording_identifiers WHERE scheme='musicbrainz' AND entity_type='recording'
          AND source IN ('user','audio_verified') AND input_video_id=?
          AND (review_disposition IN ('confirmed','unlinked') OR (review_disposition IS NULL AND status='accepted'))
        ORDER BY id DESC LIMIT 2
    ''', (video,))]


def youtube_link_unlinked(conn, video):
    """An explicit unlink also vetoes a saved local/YouTube audio association."""
    reviews = source_recording_reviews(conn, video)
    return bool(reviews and reviews[0]['disposition'] == 'unlinked')


def reference_conflicts(conn, recording, reference):
    identifiers = conn.execute('''
        SELECT recording_id,value,status FROM recording_identifiers
        WHERE scheme='musicbrainz' AND entity_type='recording'
        AND status IN ('accepted','conflicting') AND (value=? OR recording_id=? OR recording_id IN
             (SELECT id FROM recordings WHERE redirect_recording_id=?))
    ''', (reference, recording, recording))
    return any(status == 'conflicting' or resolve_recording(conn, r) != recording or value != reference
               for r, value, status in identifiers)


def _ensure_musicbrainz_recording_consistent(conn, recording, reference):
    if reference_conflicts(conn, recording, reference):
        raise ValueError(RECORDING_REFERENCE_CONFLICT)


def _other_youtube_sources(conn, recording, video):
    return [row[0] for row in conn.execute(
        'SELECT video_id FROM track_sources WHERE recording_id=? AND video_id<>?', (recording, video))]


def _separate_source_recording(conn, recording, video, now, *, reference=None):
    # An earlier association can leave the YouTube source's original recording
    # available, with its recording-level metadata and decisions intact.
    origin = conn.execute('''
        SELECT r.id FROM track_sources s
        JOIN recordings r ON r.id=(
            SELECT e.recording_id FROM source_association_events e
            WHERE e.entry_id=s.id ORDER BY e.id ASC LIMIT 1
        )
        WHERE s.video_id=? AND r.id<>? AND r.redirect_recording_id IS NULL
          AND NOT EXISTS (SELECT 1 FROM track_sources other WHERE other.recording_id=r.id)
    ''', (video, recording)).fetchone()
    if origin is not None and not reference_conflicts(conn, origin[0], reference):
        return origin[0]
    separated = conn.execute('''
        INSERT INTO recordings(identity_key,title,artist,created_at)
        SELECT ?,COALESCE(orig_title,title),COALESCE(orig_artist,artist),?
        FROM track_sources WHERE video_id=?
    ''', ('@youtube-review:' + uuid4().hex, now, video)).lastrowid
    from yt_playlist.repos import recommendation_invalidation, recording_metadata
    recording_metadata.refresh_recordings(conn, (separated,))
    recommendation_invalidation.recordings_changed(conn, (separated,))
    return separated


def _confirmation_recording(conn, recording, video, reference, replacing, now):
    if conn.execute('''
        SELECT 1 FROM recording_identifiers
        WHERE input_video_id=? AND scheme='musicbrainz' AND entity_type='recording'
          AND (status='conflicting' OR (status='accepted' AND value<>?))
    ''', (video, reference)).fetchone():
        raise ValueError(RECORDING_REFERENCE_CONFLICT)
    matched = musicbrainz_targets_for_sources(conn, (reference,)).get(reference)
    if matched is not None:
        return matched
    others = _other_youtube_sources(conn, recording, video)
    if others and (replacing or musicbrainz_recordings_for_videos(conn, others)):
        return _separate_source_recording(conn, recording, video, now, reference=reference)
    return recording


def _previous_review_recording(conn, video, review, recording):
    row = conn.execute('''
        SELECT e.previous_recording_id
        FROM track_sources s
        JOIN source_association_events e ON e.entry_id=s.id
        WHERE s.video_id=? AND e.recording_id=? AND e.source=? AND e.review_id=?
        ORDER BY e.id ASC LIMIT 1
    ''', (video, recording, SOURCE_REVIEW_ORIGIN, review)).fetchone()
    return row[0] if row else None


def _move_reviewed_source(conn, video, previous, recording, review, now, *, associate, undo=False):
    if previous == recording:
        return
    # Move only the exact YouTube source and its evidence. Keep both recordings
    # independently addressable so the listener can undo this review.
    associate(video, recording, source=SOURCE_REVIEW_ORIGIN + '_undo' if undo else SOURCE_REVIEW_ORIGIN,
              evidence={'review_id': review}, now=now, same_recording=False)


def review_musicbrainz_recording(conn, recording, video, action, *, now, reference=None,
                                 expected_review=None, associate):
    """Keep review history and return the confirmed recording for a possible composition offer."""
    reviews = source_recording_reviews(conn, video)
    current = reviews[0] if reviews else None
    current_id = current['id'] if current else 0
    if expected_review is not None and expected_review != current_id:
        raise ValueError('This recording review changed. Check the current reference and try again.')
    confirmed = current is not None and current['disposition'] == 'confirmed'
    restoring = action == 'undo_musicbrainz_recording'
    unlinking = action == 'unlink_musicbrainz_recording'
    if (unlinking and not confirmed) or (restoring and not current):
        raise ValueError('This recording review has changed.')
    if confirmed and reference == current['value'] and resolve_recording(conn, current['recording_id']) == recording:
        _ensure_musicbrainz_recording_consistent(conn, recording, reference)
        return recording
    if current:
        disposition = 'undone' if restoring else current['disposition']
        conn.execute("UPDATE recording_identifiers SET status='candidate',review_disposition=? WHERE id=?",
                     (disposition, current_id))
    if restoring:
        if resolve_recording(conn, current['recording_id']) != recording:
            raise ValueError('The YouTube source’s recording changed. Confirm its current reference again.')
        before = _previous_review_recording(conn, video, current_id, recording)
        target = resolve_recording(conn, before) if before is not None else recording
        if len(reviews) == 2 and reviews[1]['disposition'] == 'confirmed':
            previous = reviews[1]
            if resolve_recording(conn, previous['recording_id']) != target:
                raise ValueError('The YouTube source’s recording changed. Confirm its current reference again.')
            _ensure_musicbrainz_recording_consistent(conn, target, previous['value'])
            conn.execute("UPDATE recording_identifiers SET status='accepted' WHERE id=?", (previous['id'],))
        _move_reviewed_source(conn, video, recording, target, current_id, now, associate=associate, undo=True)
    elif unlinking:
        before = _previous_review_recording(conn, video, current_id, recording)
        target = recording
        local = conn.execute("SELECT 1 FROM track_sources WHERE recording_id=? AND source_type='local' LIMIT 1",
                             (recording,)).fetchone()
        if local or before is not None and _other_youtube_sources(conn, recording, video):
            target = _separate_source_recording(conn, recording, video, now)
        review = _insert_source_review(conn, target, video, current['value'], 'unlinked', 'candidate', now)
        _move_reviewed_source(conn, video, recording, target, review, now, associate=associate)
    else:
        target = _confirmation_recording(conn, recording, video, reference, confirmed, now)
        _ensure_musicbrainz_recording_consistent(conn, target, reference)
        review = _insert_source_review(conn, target, video, reference, 'confirmed', 'accepted', now)
        _move_reviewed_source(conn, video, recording, target, review, now, associate=associate)
        return target


def _insert_source_review(conn, recording, video, reference, disposition, status, now):
    return conn.execute('''
        INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,input_video_id,
                                          status,observed_at,review_disposition)
        VALUES (?,'musicbrainz','recording',?,'user',?,?,?,?)
    ''', (recording, reference, video, status, now, disposition)).lastrowid
