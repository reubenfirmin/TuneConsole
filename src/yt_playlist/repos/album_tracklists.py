"""Release publications and cached shares. Callers own transactions."""
import time
from yt_playlist.repos import recording_library, recommendation_invalidation, vibe_model_queries
from yt_playlist.repos.state_document_files import PROVIDERS


def reassign_source(conn, entry, recording):
    """Move occurrences with their exact source before publishing reassociation."""
    if conn.execute('SELECT 1 FROM album_occurrence_sources own JOIN album_occurrence_sources other '
                    'ON other.occurrence_id=own.occurrence_id JOIN track_sources e ON e.id=other.entry_id '
                    'WHERE own.entry_id=? AND other.entry_id<>? AND e.recording_id IS NOT ? LIMIT 1',
                    (entry, entry, recording)).fetchone():
        raise ValueError('Album occurrence resolution disagrees with its sources')
    conn.execute('UPDATE album_track_occurrences SET recording_id=? WHERE id IN '
                 '(SELECT occurrence_id FROM album_occurrence_sources WHERE entry_id=?) '
                 'AND recording_id IS NOT ?', (recording, entry, recording))


def associate(conn, album_id, entry_id, provider, *, first_seen=None, last_seen=None, notify=True):
    changed = conn.execute('SELECT 1 FROM album_item_observations '
                           'WHERE album_id=? AND entry_id=? AND provider=?', (album_id, entry_id, provider)).fetchone() is None
    conn.execute('INSERT INTO album_item_observations(album_id,entry_id,provider,first_seen,last_seen) VALUES (?,?,?,?,?) '
        'ON CONFLICT(album_id,entry_id,provider) WHERE entry_id IS NOT NULL DO UPDATE SET '
        'first_seen=CASE WHEN first_seen IS NULL THEN excluded.first_seen WHEN excluded.first_seen IS NULL THEN first_seen ELSE min(first_seen,excluded.first_seen) END,'
        'last_seen=CASE WHEN last_seen IS NULL THEN excluded.last_seen WHEN excluded.last_seen IS NULL THEN last_seen ELSE max(last_seen,excluded.last_seen) END '
        'WHERE (excluded.first_seen IS NOT NULL AND (first_seen IS NULL OR excluded.first_seen<first_seen)) '
        'OR (excluded.last_seen IS NOT NULL AND (last_seen IS NULL OR excluded.last_seen>last_seen))',
        (album_id,entry_id,provider,first_seen,last_seen))
    if notify:
        recommendation_invalidation.queue_refresh(conn)
        if changed:
            vibe_model_queries.evidence_changed(conn)
    return changed


def begin(conn, album_id, provider_id, *, provider='youtube', capture_kind='provider', order_status='known', expected_count=None, fetched_at=None):
    _provider_owner(conn, album_id, provider, provider_id)
    revision = conn.execute("SELECT coalesce(max(revision),0)+1 FROM album_tracklists WHERE provider=? AND provider_id=?",(provider,provider_id)).fetchone()[0]
    return conn.execute('INSERT INTO album_tracklists(album_id,provider,provider_id,revision,capture_kind,status,order_status,expected_count,fetched_at) '
        "VALUES (?,?,?,?,?,'building',?,?,?)",(album_id,provider,provider_id,revision,capture_kind,order_status,expected_count,fetched_at)).lastrowid


def occurrence(conn, tracklist_id, *, entry_id=None, recording_id=None, raw_identity_key=None, raw_source_ref=None,
               position=None, disc_number=None, track_number=None, captured_title=None, captured_credit=None, captured_source=None, legacy_row_id=None, unavailable=False):
    publication = conn.execute('SELECT status FROM album_tracklists WHERE id=?', (tracklist_id,)).fetchone()
    if publication is None or publication[0] != 'building':
        raise ValueError('Album occurrences require a building publication')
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


def finish(conn, tracklist_id, *, complete, notify=True):
    prior = conn.execute('SELECT t.status,a.current_tracklist_id,EXISTS('
        'SELECT 1 FROM album_track_occurrences o WHERE o.tracklist_id=t.id) '
        'FROM album_tracklists t JOIN albums a ON a.id=t.album_id WHERE t.id=?', (tracklist_id,)).fetchone()
    status = 'complete' if complete else 'partial'
    if prior is None or prior[0] not in ('building', status):
        raise ValueError('Published album capture cannot change')
    if complete:
        _complete(conn, tracklist_id)
    conn.execute('UPDATE album_tracklists SET status=? WHERE id=?',('complete' if complete else 'partial',tracklist_id))
    changed = bool(prior and ((prior[0] == 'building' and prior[2]) or (complete and prior[1] != tracklist_id)))
    if complete:
        album = conn.execute('SELECT album_id FROM album_tracklists WHERE id=?', (tracklist_id,)).fetchone()[0]
        previous = recording_library.affected(conn, albums=(album,))
        select(conn, album, tracklist_id, checked=True)
        recording_library.refresh(conn, previous | recording_library.affected(conn, albums=(album,)), saved=False, listened=False)
    if notify:
        recommendation_invalidation.queue_refresh(conn)
        if changed:
            vibe_model_queries.evidence_changed(conn)
    return changed


def _provider_owner(conn, album, provider, provider_id):
    if not conn.execute('SELECT 1 FROM album_provider_ids WHERE album_id=? AND provider=? AND provider_id=?',
                        (album, provider, provider_id)).fetchone():
        raise ValueError('Album tracklist belongs to another provider representation')


def _complete(conn, identity):
    row = conn.execute('SELECT t.expected_count,t.order_status,count(o.id),count(o.position),min(o.position),max(o.position) '
        'FROM album_tracklists t LEFT JOIN album_track_occurrences o ON o.tracklist_id=t.id WHERE t.id=? GROUP BY t.id',
        (identity,)).fetchone()
    if (row is None or not row[0] or row[0] != row[2]
            or (row[1] == 'known' and (row[3] != row[2] or row[4] != 0 or row[5] != row[0]-1))
            or (row[1] == 'unknown' and row[3] != 0)):
        raise ValueError('Album tracklist count or captured order is incomplete')


def select(conn, album, identity, *, checked=False):
    row = conn.execute('SELECT album_id,status FROM album_tracklists WHERE id=?', (identity,)).fetchone()
    if row is None or tuple(row) != (album, 'complete'):
        raise ValueError('Album current tracklist requires a complete owned publication')
    if not checked:
        _complete(conn, identity)
    conn.execute('UPDATE albums SET current_tracklist_id=? WHERE id=?', (identity, album))


def move(conn, identity, album):
    row = conn.execute('SELECT provider,provider_id FROM album_tracklists WHERE id=?', (identity,)).fetchone()
    if row is None:
        raise ValueError('Unknown album tracklist')
    _provider_owner(conn, album, *row)
    conn.execute('UPDATE album_tracklists SET album_id=? WHERE id=?', (album, identity))


def delete(conn, identities):
    """Remove only unselected provider revisions, rechecking inside the writer."""
    identities = tuple(identities)
    for identity in identities:
        row = conn.execute("SELECT capture_kind,status,EXISTS(SELECT 1 FROM albums WHERE current_tracklist_id=t.id) "
                           'FROM album_tracklists t WHERE id=?', (identity,)).fetchone()
        if row and (row[0] != 'provider' or row[1] not in ('complete', 'partial') or row[2]):
            raise ValueError('Published album evidence is retained')
    evidence = False
    for identity in identities:
        evidence |= conn.execute('DELETE FROM album_occurrence_sources WHERE occurrence_id IN '
            '(SELECT id FROM album_track_occurrences WHERE tracklist_id=?)', (identity,)).rowcount > 0
        evidence |= conn.execute('DELETE FROM album_track_occurrences WHERE tracklist_id=?', (identity,)).rowcount > 0
        conn.execute('DELETE FROM album_tracklists WHERE id=?', (identity,))
    return evidence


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
    changed = finish(conn,tracklist,complete=bool(rows) and complete, notify=False)
    changed |= collect(conn, provider='youtube', provider_id=provider_id, notify=False)
    recommendation_invalidation.queue_refresh(conn)
    if changed:
        vibe_model_queries.evidence_changed(conn)
    return tracklist


def collect(conn, *, provider, provider_id, keep=2, notify=True):
    """Bound this publication's unreferenced revisions."""
    if keep<0:
        raise ValueError('Retained revision count cannot be negative')
    unused = conn.execute("SELECT t.id,t.provider,t.provider_id,t.status FROM album_tracklists t "
        "WHERE t.provider=? AND t.provider_id=? AND t.capture_kind='provider' "
        "AND t.status IN ('complete','partial') AND NOT EXISTS(SELECT 1 FROM albums a WHERE a.current_tracklist_id=t.id) "
        'ORDER BY t.status,t.id DESC', (provider, provider_id)).fetchall()
    retained, removed, evidence = {}, False, False
    for row in unused:
        group = (row['provider'],row['provider_id'],row['status'])
        retained[group] = retained.get(group,0)+1
        if retained[group]<=keep:
            continue
        evidence |= delete(conn, (row['id'],))
        removed = True
    if removed and notify:
        recommendation_invalidation.queue_refresh(conn)
    if evidence and notify:
        vibe_model_queries.evidence_changed(conn)
    return evidence


def freeze(conn, album_id, provider_id, title, videos):
    """Remember the last share for the exact provider ID."""
    if any(not isinstance(video,str) or not video.strip() for video in videos):
        raise ValueError('An album share requires exact source references')
    updated = conn.execute('UPDATE album_provider_ids SET share_order='
        '(SELECT COALESCE(MAX(share_order),0)+1 FROM album_provider_ids) '
        "WHERE provider='youtube' AND provider_id=? AND album_id=?",
        (provider_id, album_id))
    if updated.rowcount != 1:
        raise ValueError('Album share requires its exact provider release')
    PROVIDERS.write(conn, f'share:{provider_id}', {'title': title, 'video_ids': list(videos)})


def cached_share(conn, album_id, provider_id):
    row = conn.execute("SELECT p.provider_id FROM albums a JOIN album_provider_ids p "
        "ON p.album_id=COALESCE(a.canonical_album_id,a.id) WHERE a.id=? "
        "AND p.provider='youtube' AND p.share_order IS NOT NULL "
        "ORDER BY p.provider_id=? DESC,p.share_order DESC LIMIT 1", (album_id, provider_id)).fetchone()
    return PROVIDERS.read(conn, f'share:{row[0]}') if row else None


def merge(conn, target, retired, *, notify=True):
    """Retain tracklist revisions across a verified provider-alias merge."""
    old = conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?',(retired,)).fetchone()[0]
    current = conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?',(target,)).fetchone()[0]
    changed = old is not None
    conn.execute('UPDATE albums SET current_tracklist_id=NULL WHERE id=?',(retired,))
    for row in conn.execute('SELECT t.id,p.album_id FROM album_tracklists t LEFT JOIN album_provider_ids p '
                            'ON p.provider=t.provider AND p.provider_id=t.provider_id WHERE t.album_id=?', (retired,)).fetchall():
        move(conn, row[0], row[1])
    for row in conn.execute('SELECT * FROM album_item_observations WHERE album_id=?',(retired,)).fetchall():
        changed = True
        prior = conn.execute('SELECT id FROM album_item_observations WHERE album_id=? AND entry_id IS ? AND provider=?',
                             (target,row['entry_id'],row['provider'])).fetchone() if row['entry_id'] is not None else None
        if prior:
            associate(conn,target,row['entry_id'],row['provider'],first_seen=row['first_seen'],last_seen=row['last_seen'], notify=False)
            conn.execute('DELETE FROM album_item_observations WHERE id=?',(row['id'],))
        else:
            conn.execute('UPDATE album_item_observations SET album_id=? WHERE id=?',(target,row['id']))
    if current is None and old is not None and conn.execute(
            'SELECT 1 FROM album_tracklists WHERE id=? AND album_id=?', (old, target)).fetchone():
        select(conn, target, old)
    if changed and notify:
        vibe_model_queries.evidence_changed(conn)
    return changed


def reassociate(conn, old_recording, new_recording):
    if old_recording == new_recording:
        return
    changed = conn.execute('UPDATE album_track_occurrences SET recording_id=? WHERE recording_id=? '
        'AND NOT EXISTS(SELECT 1 FROM album_occurrence_sources s WHERE s.occurrence_id=album_track_occurrences.id)',(new_recording,old_recording))
    changed = changed.rowcount > 0
    changed |= conn.execute('UPDATE album_item_observations SET recording_id=? WHERE entry_id IS NULL AND recording_id=?',(new_recording,old_recording)).rowcount > 0
    if changed:
        vibe_model_queries.evidence_changed(conn)
