"""Relationship evidence files, composition work references, and mix-context state."""
import json

from yt_playlist.core.metadata_values import corrected_field_bit
from yt_playlist.repos import recording_reviews, recording_versions
from yt_playlist.repos import recommendation_invalidation
from yt_playlist.repos.recording_versions import CURRENT, RELATIONSHIP_REVISION
from yt_playlist.repos.state_document_files import REDIRECTS


def _compact_evidence(value):
    if isinstance(value, dict):
        compacted = {}
        for key, item in value.items():
            cleaned = _compact_evidence(item)
            if cleaned is not None and (key == 'attributes' or (cleaned != [] and cleaned != {})):
                compacted[key] = cleaned
        return compacted
    if isinstance(value, list):
        return [cleaned for item in value
                if (cleaned := _compact_evidence(item)) is not None and cleaned != [] and cleaned != {}]
    return value


def _normalize_evidence(evidence):
    normalized = json.loads(json.dumps(evidence or {}, sort_keys=True))
    if not isinstance(normalized, dict):
        raise ValueError('Relationship evidence must be an object')
    return _compact_evidence(normalized)


def _work_reference_column(evidence):
    ref = evidence.get('work_reference')
    return ref.strip() if isinstance(ref, str) and ref.strip() else None


def _inference_group_columns(evidence):
    if 'inference_group' not in evidence:
        return None, 0
    group = evidence.get('inference_group')
    return (group.strip() if isinstance(group, str) and group.strip() else None), 1


def recording_evidence(conn, recording_id, *, cache=None):
    if cache is not None and recording_id in cache:
        return cache[recording_id]
    doc = REDIRECTS.read(conn, f'relationships:{recording_id}') or {}
    if cache is not None:
        cache[recording_id] = doc
    return doc


def relationship_evidence(conn, recording_id, relationship_id, *, cache=None):
    return dict(recording_evidence(conn, recording_id, cache=cache).get(str(relationship_id)) or {})


def _store_relationship_evidence(conn, recording_id, relationship_id, evidence):
    doc = dict(REDIRECTS.read(conn, f'relationships:{recording_id}') or {})
    doc[str(relationship_id)] = evidence
    REDIRECTS.write(conn, f'relationships:{recording_id}', doc)


def _prune_relationship_evidence(conn, pruned_by_recording):
    if not pruned_by_recording or not REDIRECTS.available(conn):
        return
    for recording_id, pruned_ids in pruned_by_recording.items():
        doc = REDIRECTS.read(conn, f'relationships:{recording_id}')
        if not doc:
            continue
        remaining = {key: val for key, val in doc.items() if int(key) not in pruned_ids}
        if len(remaining) == len(doc):
            continue
        if remaining:
            REDIRECTS.write(conn, f'relationships:{recording_id}', remaining)
        else:
            REDIRECTS.clear(conn, f'relationships:{recording_id}')


def _work(conn, title, work_id):
    if work_id is not None:
        if conn.execute('SELECT 1 FROM musical_works WHERE id=?', (work_id,)).fetchone() is None:
            raise ValueError('That composition is no longer available.')
        return work_id
    title = (title or '').strip()
    if not title or len(title) > 500:
        raise ValueError('Enter a composition title.')
    return conn.execute('INSERT INTO musical_works(title) VALUES (?)', (title,)).lastrowid


def _changed(conn):
    current = REDIRECTS.read(conn, RELATIONSHIP_REVISION)
    REDIRECTS.write(conn, RELATIONSHIP_REVISION, int(current or 0) + 1)
    recommendation_invalidation.queue_refresh(conn)


def source_reassociated(conn, previous, target):
    if previous != target and (recording_versions.groups_for_recording(conn, previous) or recording_versions.groups_for_recording(conn, target)):
        _changed(conn)


def set_mix_context(conn, video, mix):
    if mix not in (None, 'mixed', 'unmixed'):
        raise ValueError('Choose a source mix context.')
    previous = conn.execute('SELECT mix_context FROM track_sources WHERE video_id=?', (video,)).fetchone()
    mix_bit = corrected_field_bit('mix_context')
    updated = conn.execute('''
        UPDATE track_sources SET mix_context=?,
            corrected_fields_mask = corrected_fields_mask | ?
        WHERE video_id=? AND (mix_context IS NOT ? OR (corrected_fields_mask & ?) = 0)
    ''', (mix, mix_bit, video, mix, mix_bit))
    if updated.rowcount and previous and previous[0] != mix:
        _changed(conn)


def _work_reference(conn, recording, work, scheme, reference, source, status, now):
    conn.execute('''
        INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,status,observed_at,work_id)
        SELECT ?,?,'work',?,?,?,?,? WHERE NOT EXISTS (
            SELECT 1 FROM recording_identifiers WHERE recording_id=? AND scheme=? AND entity_type='work'
                AND value=? AND work_id=? AND source=? AND status=?
        )
    ''', (recording, scheme, reference, source, status, now, work, recording, scheme, reference, work, source, status))


def _reference_values(evidence):
    refs = {tuple(ref) for ref in evidence.get('work_references', ())}
    if evidence.get('scheme') and evidence.get('work_reference'):
        refs.add((evidence['scheme'], evidence['work_reference']))
    return refs


def _active_work_references(conn, recording, work):
    rows = conn.execute(f'''
        SELECT l.id FROM recording_relationships l WHERE l.recording_id=? AND l.work_id=?
          AND l.status='accepted' AND {CURRENT}
    ''', (recording, work)).fetchall()
    if not rows:
        return set()
    doc = recording_evidence(conn, recording)
    return {ref for (rel_id,) in rows for ref in _reference_values(doc.get(str(rel_id)) or {})}


def _sync_work_references(conn, recording, work, removed, added, now, *, removed_source, added_source):
    if removed:
        still_used = _active_work_references(conn, recording, work)
        conn.executemany('''
            DELETE FROM recording_identifiers WHERE recording_id=? AND work_id=? AND scheme=? AND value=?
              AND entity_type='work' AND source=? AND status='accepted'
        ''', [(recording, work, scheme, reference, removed_source)
              for scheme, reference in removed - still_used])
    for scheme, reference in sorted(added):
        if _referenced_works(conn, scheme, reference) - {work}:
            raise ValueError('This identifier already refers to a different local composition.')
        _work_reference(conn, recording, work, scheme, reference, added_source, 'accepted', now)


def _referenced_works(conn, scheme, reference):
    rows = conn.execute('''
        SELECT id,recording_id,work_id,source,status
        FROM recording_identifiers WHERE scheme=? AND value=? AND entity_type='work'
        AND status<>'conflicting' AND work_id IS NOT NULL
    ''', (scheme, reference)).fetchall()
    works = set()
    for binding, recording, work, source, status in rows:
        # An earlier undo could leave an accepted reference without its relationship.
        if (source == 'user' and status == 'accepted'
                and (scheme, reference) not in _active_work_references(conn, recording, work)):
            conn.execute('DELETE FROM recording_identifiers WHERE id=?', (binding,))
        else:
            works.add(work)
    return works


def genre_work(conn, recording, reference):
    """Reuse one accepted MusicBrainz work without accepting a new relationship.

    A rejected, withdrawn, conflicting or multiple work conclusion must not be
    replaced silently by another provider request. Return its disposition too.
    """
    rows = conn.execute(f'''
        SELECT l.id,l.status FROM recording_relationships l
        WHERE l.recording_id=? AND l.kind='performance_of' AND {CURRENT}
    ''', (recording,)).fetchall()
    if not rows:
        return None, False
    accepted = [row for row in rows if row['status'] == 'accepted']
    if any(row['status'] in ('rejected', 'withdrawn') for row in rows) or len(accepted) > 1:
        return None, True
    if not accepted:
        return None, False
    evidence = relationship_evidence(conn, recording, accepted[0]['id'])
    if evidence.get('recording_reference') != reference:
        return None, True
    return evidence, False


def _reviewable_work_evidence(conn, recording, row, *, cache=None):
    owner_recording = row['recording_id']
    evidence = relationship_evidence(conn, owner_recording, row['id'], cache=cache)
    if row['status'] != 'candidate' or row['source'] != 'musicbrainz':
        return evidence
    while True:
        reference = evidence.get('recording_reference')
        if not reference or _has_recording_reference(conn, recording, reference):
            return evidence
        row = conn.execute('''
            SELECT id,recording_id,previous_id FROM recording_relationships
            WHERE id=? AND status='candidate' AND source='musicbrainz'
        ''', (row['previous_id'],)).fetchone()
        if row is None:
            return None
        evidence = relationship_evidence(conn, row['recording_id'], row['id'], cache=cache)


def _has_recording_reference(conn, recording, reference):
    if any(source['target'] == recording for source in recording_reviews.exact_musicbrainz_sources(conn, 'value', (reference,))):
        return True
    return conn.execute('''
        SELECT 1 FROM recordings r JOIN track_sources s ON s.recording_id=r.id
        WHERE r.id=? AND r.identity_key=? AND s.library_origin='local_music'
    ''', (recording, '@musicbrainz-recording:' + reference)).fetchone() is not None
