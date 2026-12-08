"""Release publications and cached shares. Callers own transactions."""
import json
import time


def associate(conn, album_id, entry_id, provider, *, first_seen=None, last_seen=None):
    conn.execute('INSERT INTO album_item_observations(album_id,entry_id,provider,first_seen,last_seen) VALUES (?,?,?,?,?) '
        'ON CONFLICT(album_id,entry_id,provider) WHERE entry_id IS NOT NULL DO UPDATE SET '
        'first_seen=CASE WHEN first_seen IS NULL THEN excluded.first_seen WHEN excluded.first_seen IS NULL THEN first_seen ELSE min(first_seen,excluded.first_seen) END,'
        'last_seen=CASE WHEN last_seen IS NULL THEN excluded.last_seen WHEN excluded.last_seen IS NULL THEN last_seen ELSE max(last_seen,excluded.last_seen) END',
        (album_id,entry_id,provider,first_seen,last_seen))


def begin(conn, album_id, provider_id, *, provider='youtube', capture_kind='provider', order_status='known', expected_count=None, fetched_at=None):
    revision = conn.execute("SELECT coalesce(max(revision),0)+1 FROM album_tracklists WHERE provider=? AND provider_id=?",(provider,provider_id)).fetchone()[0]
    return conn.execute('INSERT INTO album_tracklists(album_id,provider,provider_id,revision,capture_kind,status,order_status,expected_count,fetched_at) '
        "VALUES (?,?,?,?,?,'building',?,?,?)",(album_id,provider,provider_id,revision,capture_kind,order_status,expected_count,fetched_at)).lastrowid


def occurrence(conn, tracklist_id, *, entry_id=None, recording_id=None, raw_identity_key=None, raw_source_ref=None,
               position=None, disc_number=None, track_number=None, captured_title=None, captured_credit=None, captured_source=None, legacy_row_id=None, unavailable=False):
    entry = conn.execute('SELECT recording_id,video_id,source_ref,source_type,local_id,title,artist FROM track_sources WHERE id=?',
                         (entry_id,)).fetchone() if entry_id is not None else None
    if entry_id is not None and entry is None:
        raise ValueError('Unknown album occurrence source')
    if entry is not None:
        if recording_id is not None and recording_id!=entry['recording_id']:
            raise ValueError('Album occurrence source disagrees with its recording')
        recording_id = entry['recording_id']
        captured_title = entry['title'] if captured_title is None else captured_title
        captured_credit = entry['artist'] if captured_credit is None else captured_credit
        raw_source_ref = raw_source_ref or entry['video_id'] or entry['local_id'] or entry['source_ref']
    result = conn.execute('INSERT INTO album_track_occurrences(tracklist_id,position,disc_number,track_number,recording_id,'
        'captured_title,captured_credit,raw_identity_key,raw_source_ref,resolution_status,captured_source,legacy_row_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
        (tracklist_id,position,disc_number,track_number,recording_id,captured_title,captured_credit,raw_identity_key,raw_source_ref,
         'resolved' if recording_id is not None else 'unavailable' if unavailable else 'unresolved',captured_source,legacy_row_id)).lastrowid
    if entry is not None:
        provider = entry['source_type']
        conn.execute('INSERT INTO album_occurrence_sources VALUES (?,?,?)',(result,entry_id,provider))
    return result


def finish(conn, tracklist_id, *, complete):
    conn.execute('UPDATE album_tracklists SET status=? WHERE id=?',('complete' if complete else 'partial',tracklist_id))
    if complete:
        conn.execute('UPDATE albums SET current_tracklist_id=? WHERE id=(SELECT album_id FROM album_tracklists WHERE id=?)',
                     (tracklist_id,tracklist_id))


def cache(conn, album_id, provider_id, keys, *, entries=None, now=None, complete=True, expected_count=None):
    rows = []
    if entries is not None:
        rows = [dict(value,position=i) for i,value in enumerate(entries)]
    else:
        # Legacy callers did not capture order. Keep repetitions, without
        # interpreting iteration order as a musical position.
        for key in keys:
            found = conn.execute('SELECT DISTINCT e.id FROM track_sources e JOIN recordings r ON r.id=e.recording_id '
                'JOIN album_tracks t ON t.entry_id=e.id WHERE t.album_id=? AND r.identity_key=?',(album_id,key)).fetchall()
            recording = conn.execute('SELECT id FROM recordings WHERE identity_key=?',(key,)).fetchone()
            rows.append({'entry_id':found[0][0]} if len(found)==1 else
                        {'recording_id':recording[0] if recording else None,'raw_identity_key':key})
    tracklist = begin(conn,album_id,provider_id,capture_kind='provider' if entries is not None else 'legacy_full',
        order_status='known' if entries is not None else 'unknown',expected_count=len(rows) if expected_count is None and complete else expected_count,
        fetched_at=time.time() if now is None else now)
    for row in rows:
        occurrence(conn,tracklist,**row)
    finish(conn,tracklist,complete=bool(rows) and complete)
    collect(conn, provider='youtube', provider_id=provider_id)
    return tracklist


def collect(conn, *, provider, provider_id, keep=2):
    """Bound this publication's unreferenced revisions."""
    if keep<0:
        raise ValueError('Retained revision count cannot be negative')
    unused = conn.execute("SELECT t.id,t.provider,t.provider_id,t.status FROM album_tracklists t "
        "WHERE t.provider=? AND t.provider_id=? AND t.capture_kind='provider' "
        "AND t.status IN ('complete','partial') AND NOT EXISTS(SELECT 1 FROM albums a WHERE a.current_tracklist_id=t.id) "
        'ORDER BY t.status,t.id DESC', (provider, provider_id)).fetchall()
    retained = {}
    for row in unused:
        group = (row['provider'],row['provider_id'],row['status'])
        retained[group] = retained.get(group,0)+1
        if retained[group]<=keep:
            continue
        conn.execute('DELETE FROM album_occurrence_sources WHERE occurrence_id IN (SELECT id FROM album_track_occurrences WHERE tracklist_id=?)',(row['id'],))
        conn.execute('DELETE FROM album_track_occurrences WHERE tracklist_id=?',(row['id'],))
        conn.execute('DELETE FROM album_tracklists WHERE id=?',(row['id'],))


def freeze(conn, album_id, provider_id, title, videos):
    """Remember the last share for the exact provider ID."""
    if any(not isinstance(video,str) or not video.strip() for video in videos):
        raise ValueError('An album share requires exact source references')
    payload = json.dumps({'title': title, 'video_ids': list(videos)}, separators=(',', ':'))
    updated = conn.execute('UPDATE album_provider_ids SET share_json=?,share_order='
        '(SELECT COALESCE(MAX(share_order),0)+1 FROM album_provider_ids) '
        "WHERE provider='youtube' AND provider_id=? AND album_id=?",
        (payload, provider_id, album_id))
    if updated.rowcount != 1:
        raise ValueError('Album share requires its exact provider release')


def cached_share(conn, album_id, provider_id):
    row = conn.execute("SELECT p.share_json FROM albums a JOIN album_provider_ids p "
        "ON p.album_id=COALESCE(a.canonical_album_id,a.id) WHERE a.id=? "
        "AND p.provider='youtube' AND p.share_json IS NOT NULL "
        "ORDER BY p.provider_id=? DESC,p.share_order DESC LIMIT 1", (album_id, provider_id)).fetchone()
    return json.loads(row[0]) if row else None


def merge(conn, target, retired):
    """Retain tracklist revisions across a verified provider-alias merge."""
    old = conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?',(retired,)).fetchone()[0]
    current = conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?',(target,)).fetchone()[0]
    conn.execute('UPDATE albums SET current_tracklist_id=NULL WHERE id=?',(retired,))
    conn.execute(
        'UPDATE album_tracklists SET album_id=('
        'SELECT p.album_id FROM album_provider_ids p '
        'WHERE p.provider=album_tracklists.provider AND p.provider_id=album_tracklists.provider_id'
        ') WHERE album_id=?', (retired,))
    for row in conn.execute('SELECT * FROM album_item_observations WHERE album_id=?',(retired,)).fetchall():
        prior = conn.execute('SELECT id FROM album_item_observations WHERE album_id=? AND entry_id IS ? AND provider=?',
                             (target,row['entry_id'],row['provider'])).fetchone() if row['entry_id'] is not None else None
        if prior:
            associate(conn,target,row['entry_id'],row['provider'],first_seen=row['first_seen'],last_seen=row['last_seen'])
            conn.execute('DELETE FROM album_item_observations WHERE id=?',(row['id'],))
        else:
            conn.execute('UPDATE album_item_observations SET album_id=? WHERE id=?',(target,row['id']))
    if current is None and old is not None and conn.execute(
            'SELECT 1 FROM album_tracklists WHERE id=? AND album_id=?', (old, target)).fetchone():
        conn.execute('UPDATE albums SET current_tracklist_id=? WHERE id=?',(old,target))


def reassociate(conn, old_recording, new_recording):
    conn.execute('UPDATE album_track_occurrences SET recording_id=? WHERE recording_id=? '
        'AND NOT EXISTS(SELECT 1 FROM album_occurrence_sources s WHERE s.occurrence_id=album_track_occurrences.id)',(new_recording,old_recording))
    conn.execute('UPDATE album_item_observations SET recording_id=? WHERE entry_id IS NULL AND recording_id=?',(new_recording,old_recording))
