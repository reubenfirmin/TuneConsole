"""Persist retained ratings and their effects on recording feedback."""
from math import inf, nextafter

from yt_playlist.core.rating_feedback import PRIORITY, Rating, _association_donor, _earliest, correction_feedback
from yt_playlist.core.track_policy import combined_ratings
from yt_playlist.core.sql import chunked, in_placeholders


def has_youtube_rating(conn, video_id):
    return conn.execute(
        "SELECT 1 FROM item_ratings WHERE video_id=? AND status IN ('LIKE','DISLIKE') LIMIT 1",
        (video_id,),
    ).fetchone() is not None


def rating_rows(conn, keys):
    """Read each device recording and account YouTube source contribution once."""
    keys = sorted(set(keys) - {None})
    if not keys:
        return []
    slots = in_placeholders(keys)
    return [dict(row) for row in conn.execute(
            'SELECT r.identity_key,ir.video_id,ir.recording_reference,ir.rowid AS observation_id,'
            'ir.status,ir.source,ir.observed_at,'
            "f.kind='unban' unbanned,f.created_at unbanned_at FROM item_ratings ir "
            'LEFT JOIN track_sources y ON y.video_id=ir.video_id '
            'JOIN recordings origin ON origin.id=COALESCE(ir.recording_id,y.recording_id) '
            'JOIN recordings r ON r.id=COALESCE(origin.redirect_recording_id,origin.id) '
            "LEFT JOIN rec_feedback f ON f.item_key=r.identity_key AND f.surface='rating_override' "
            "AND f.kind='unban' AND f.scope='' "
            f'WHERE r.identity_key IN ({slots})', keys)]


def _device_rating(conn, recording):
    return conn.execute('''SELECT ir.status,ir.observed_at,ir.recording_reference FROM item_ratings ir
        JOIN recordings origin ON origin.id=ir.recording_id
        WHERE ir.account_id IS NULL AND COALESCE(origin.redirect_recording_id,origin.id)=?
        ORDER BY ir.observed_at DESC,ir.rowid DESC LIMIT 1''', (recording,)).fetchone()


def device_rating(conn, media_id):
    source = conn.execute('SELECT COALESCE(r.redirect_recording_id,r.id) FROM track_sources s '
                          "JOIN recordings r ON r.id=s.recording_id WHERE s.source_type='local' AND s.local_id=?",
                          (media_id,)).fetchone()
    row = _device_rating(conn, source[0]) if source else None
    return row[0] if row else 'INDIFFERENT'


def rate_local_recording(conn, media_id, reference, status, now):
    row = conn.execute('SELECT r.id,r.identity_key FROM track_sources s '
                       'JOIN recordings origin ON origin.id=s.recording_id '
                       'JOIN recordings r ON r.id=COALESCE(origin.redirect_recording_id,origin.id) '
                       "WHERE s.source_type='local' AND s.local_id=? AND s.library_origin='local_music'",
                       (media_id,)).fetchone()
    if row is None:
        return None
    prior = _device_rating(conn, row['id'])
    if prior and prior['observed_at'] > now:
        return row['identity_key']
    return _write_device_rating(conn, row, reference, status, now, prior)


def rate_recording(conn, recording_id, status, now):
    """Retain an explicit recording action independently of provider delivery."""
    row = conn.execute('SELECT id,identity_key FROM recordings WHERE id=?', (recording_id,)).fetchone()
    if row is None:
        return None
    prior = _device_rating(conn, recording_id)
    if prior and prior['observed_at'] > now:
        return row['identity_key']
    if prior:
        reference = prior['recording_reference']
    else:
        identity = row['identity_key'] or ''
        if identity.startswith('@musicbrainz-recording:'):
            reference = identity.removeprefix('@musicbrainz-recording:')
        elif identity.startswith('@local-recording:'):
            reference = identity.removeprefix('@local-recording:')
        else:
            reference = f'recording:{recording_id}'
    return _write_device_rating(conn, row, reference, status, now, prior, source='action')


def _write_device_rating(conn, row, reference, status, now, prior, *, source='api'):
    if prior and prior['status'] == status:
        return row['identity_key']
    at = max(now, nextafter(prior['observed_at'], inf)) if prior else now
    conn.execute(
        'INSERT INTO item_ratings(recording_id,recording_reference,status,source,observed_at) '
        'VALUES (?,?,?,?,?) ON CONFLICT(recording_reference) WHERE account_id IS NULL DO UPDATE SET '
        'recording_id=excluded.recording_id,status=excluded.status,source=excluded.source,observed_at=excluded.observed_at',
        (row['id'], reference, status, source, at))
    return row['identity_key']


def resolve_device_recording(conn, reference, new_recording):
    prior = conn.execute(
        'SELECT ir.recording_id,active.identity_key FROM item_ratings ir JOIN recordings r ON r.id=ir.recording_id '
        'JOIN recordings active ON active.id=COALESCE(r.redirect_recording_id,r.id) '
        'WHERE ir.account_id IS NULL AND ir.recording_reference=?', (reference,)).fetchone()
    if prior is None or prior['recording_id'] == new_recording:
        return
    old_key = prior['identity_key']
    new_key = conn.execute('SELECT identity_key FROM recordings WHERE id=?', (new_recording,)).fetchone()[0]
    keys = {old_key, new_key}
    if len(keys) == 2:
        provenance = correction_feedback(feedback_rows(conn, keys), rating_rows(conn, keys), None, old_key, new_key,
                                         merge_recordings=False, device_reference=reference)
    conn.execute('UPDATE item_ratings SET recording_id=? WHERE account_id IS NULL AND recording_reference=?',
                 (new_recording, reference))
    if len(keys) == 2:
        states = combined_ratings(rating_rows(conn, keys))
        states.setdefault(old_key, Rating('INDIFFERENT', 0))
        apply(conn, states, prior_feedback=provenance)


def _preserve_guard(conn, key, prior_rows):
    # Graduation belongs to the retained contribution even when a dislike masks
    # it, or a destination feedback row already exists. Never re-arm learning.
    guard = _earliest([row for row in prior_rows if row['kind'] == 'like_grad'])
    if guard is not None:
        conn.execute(
            'INSERT INTO rec_feedback(surface,item_key,kind,reason,scope,until,created_at) '
            "VALUES ('like_grad',?,'like_grad',?, '',NULL,?) "
            'ON CONFLICT(surface,item_key,scope) DO UPDATE SET '
            'created_at=excluded.created_at,reason=excluded.reason '
            'WHERE rec_feedback.created_at IS NULL OR excluded.created_at<rec_feedback.created_at',
            (key, guard['reason'], guard['created_at']))


def apply(conn, states, *, dislike_seconds=None, prior_feedback=None):
    """Apply already-combined states and return newly inserted likes for graduation.

    Association corrections pass prior feedback by destination and no dislike duration: they
    relocate established feedback, preserving its age/expiry and graduation guard,
    rather than treating an identity correction as a new user action.
    """
    new_likes = {}
    for key, rating in states.items():
        if not key or rating.status not in PRIORITY:
            continue
        prior_rows = prior_feedback.get(key, ()) if prior_feedback else ()
        if dislike_seconds is None:
            _preserve_guard(conn, key, prior_rows)
        kind = rating.status.lower()
        conn.execute("DELETE FROM rec_feedback WHERE item_key=? AND kind IN ('like','dislike') "
                     "AND kind<>?", (key, kind))
        if rating.status == 'INDIFFERENT':
            continue
        surface = 'like' if kind == 'like' else 'sync'
        existing = conn.execute(
            "SELECT * FROM rec_feedback WHERE surface=? AND item_key=? AND scope='' AND kind=?",
            (surface, key, kind)).fetchone()
        donor = _association_donor(prior_rows, kind, existing)
        if existing:
            if dislike_seconds is None:
                # A verified merge keeps the earliest established same-polarity
                # evidence and its original expiry instead of renewing suppression.
                reason = rating.provenance if kind == 'like' else existing['reason']
                conn.execute("UPDATE rec_feedback SET created_at=?,until=?,reason=? "
                             "WHERE surface=? AND item_key=? AND scope=''",
                             (donor['created_at'], donor['until'], reason, surface, key))
            if kind == 'like' and rating.provenance == 'action':
                conn.execute("UPDATE rec_feedback SET reason='action' WHERE surface='like' "
                             "AND item_key=? AND scope=''", (key,))
            continue
        if dislike_seconds is None and (not prior_rows or (kind == 'dislike' and donor is None)):
            # Unresolved/pending ratings have not produced model feedback yet. Let their
            # normal ingestion owner resolve and learn them, even after an association change.
            continue
        created_at = donor['created_at'] if donor else rating.observed_at
        until = (donor['until'] if donor else rating.observed_at + dislike_seconds
                 ) if kind == 'dislike' else None
        conn.execute(
            'INSERT INTO rec_feedback(surface,item_key,kind,reason,scope,until,created_at) '
            "VALUES (?,?,?,?,'',?,?)",
            (surface, key, kind, rating.provenance if kind == 'like' else None, until, created_at))
        if kind == 'like':
            new_likes[key] = Rating('LIKE', created_at, rating.provenance)
    return new_likes


def feedback_rows(conn, keys):
    keys = sorted(set(keys) - {None})
    result = []
    for batch in chunked(keys):
        slots = in_placeholders(batch)
        result.extend(dict(row) for row in conn.execute(
            f"SELECT * FROM rec_feedback WHERE item_key IN ({slots}) "
            "AND kind IN ('like','dislike','like_grad')", batch))
    return sorted(result, key=lambda row: (row['created_at'] or 0, row['item_key']))
