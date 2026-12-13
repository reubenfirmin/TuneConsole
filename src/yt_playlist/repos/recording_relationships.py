"""Local composition and version relationships. All edits run in the caller's transaction."""
import json
from uuid import uuid4

from yt_playlist.core.action_policy import UNDO_RETENTION_SECONDS
from yt_playlist.core.metadata_values import corrected_field_bit
from yt_playlist.repos import recording_reviews, recording_versions, worker_settings
from yt_playlist.repos.recording_versions import CURRENT, RECORDING_KINDS, REVISION, WHOLE_RECORDING_KINDS
from yt_playlist.repos import recommendation_invalidation
from yt_playlist.repos.catalog_keys import resolve_recording
from yt_playlist.repos.state_document_files import REDIRECTS
from yt_playlist.core.sql import chunked, in_placeholders


TARGETS = ('work_id', 'related_recording_id', 'version_group_id')


def _normalize_evidence(evidence):
    normalized = json.loads(json.dumps(evidence or {}, sort_keys=True))
    if not isinstance(normalized, dict):
        raise ValueError('Relationship evidence must be an object')
    return normalized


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


def recording_for_video(conn, video, *, local_id=None):
    if local_id is None:
        row = conn.execute('SELECT recording_id FROM track_sources WHERE video_id=?', (video,)).fetchone()
    else:
        row = conn.execute("SELECT recording_id FROM track_sources WHERE source_type='local' AND local_id=? "
                           "AND library_origin='local_music'", (local_id,)).fetchone()
    if row is None:
        raise ValueError('Choose a track in your catalog.')
    return resolve_recording(conn, row[0])


def detail(conn, video, *, include_musicbrainz=False, include_works=True, local_id=None, now=None):
    recording = recording_for_video(conn, video, local_id=local_id)
    rows = [dict(row) for row in conn.execute(f'''
        WITH {recording_versions.target_recordings_cte()},
        matched_ids(id) AS (
            SELECT l.id FROM target_recordings tr
            CROSS JOIN recording_relationships l ON l.recording_id=tr.id
            WHERE {CURRENT}
            UNION
            SELECT l.id FROM target_recordings tr
            CROSS JOIN recording_relationships l ON l.related_recording_id=tr.id
            WHERE l.related_recording_id IS NOT NULL AND {CURRENT}
        )
        SELECT l.*,w.title AS work_title,r.title AS related_title,r.artist AS related_artist,r.id AS related_recording,
               (SELECT s.video_id FROM track_sources s WHERE s.recording_id=r.id AND s.video_id IS NOT NULL
                ORDER BY s.effective_available IS 0,s.id LIMIT 1) AS related_video,
               (l.recording_id IN (SELECT id FROM target_recordings)) AS editable
        FROM matched_ids m
        CROSS JOIN recording_relationships l ON l.id=m.id
        LEFT JOIN recordings origin ON origin.id=CASE WHEN l.recording_id IN (SELECT id FROM target_recordings)
             THEN l.related_recording_id ELSE l.recording_id END
        LEFT JOIN recordings r ON r.id=COALESCE(origin.redirect_recording_id,origin.id)
        LEFT JOIN musical_works w ON w.id=l.work_id
        ORDER BY l.status='candidate' DESC,l.observed_at DESC,l.id DESC
    ''', (recording, recording))]
    groups = recording_versions.groups_for_recording(conn, recording)
    members = {group: [] for group in groups}
    work_ids = set()
    if groups:
        memberships, composition_groups = recording_versions.group_memberships(conn, only_groups=groups)
        key = conn.execute('SELECT identity_key FROM recordings WHERE id=?', (recording,)).fetchone()[0]
        if include_musicbrainz:
            work_ids = {int(group.removeprefix('work:')) for group in memberships.get(key, ())
                        if group.startswith('work:') and group.removeprefix('work:').isdigit()}
    for group in groups:
        composition = composition_groups.get(group)
        visible_groups = {group}
        if composition in memberships.get(key, ()):
            visible_groups.add(composition)
        keys = [member for member, member_groups in memberships.items()
                if member != key and visible_groups.intersection(member_groups)]
        members[group] = recording_versions.member_tracks(conn, keys)
    evidence_cache = {}
    rows = [{**row, 'evidence': evidence} for row in rows
            if (evidence := _reviewable_work_evidence(conn, recording, row, cache=evidence_cache)) is not None]
    batch_cutoff = (now - UNDO_RETENTION_SECONDS,) if now is not None else ()
    having_recent = ' HAVING MAX(l.observed_at) >= ?' if now is not None else ''
    batches = [row[0] for row in conn.execute(f'''
        WITH {recording_versions.target_recordings_cte()}
        SELECT l.change_id FROM target_recordings tr
        CROSS JOIN recording_relationships l ON l.recording_id=tr.id
        WHERE l.source='user' AND {CURRENT}
          AND NOT EXISTS (SELECT 1 FROM recording_relationships b JOIN recording_relationships n
                          ON n.previous_id=b.id WHERE b.change_id=l.change_id)
        GROUP BY l.change_id{having_recent} ORDER BY MAX(l.id) DESC
    ''', (recording, recording, *batch_cutoff))]
    compositions = ([dict(row) for row in conn.execute(
        'SELECT id,title FROM musical_works ORDER BY title COLLATE NOCASE,id')]
        if include_works else [])
    same_recording = [] if local_id else [dict(row) for row in conn.execute('''
        SELECT t.video_id,t.title,t.artist,s.mix_context FROM track_sources s JOIN catalog_tracks t ON t.id=s.id
        WHERE s.recording_id=? AND s.video_id<>? ORDER BY s.id
    ''', (recording, video))]
    mix, recording_refs, review = None, set(), None
    if local_id is None:
        mix = conn.execute('SELECT mix_context FROM track_sources WHERE video_id=?', (video,)).fetchone()[0]
        recording_refs = set(recording_reviews.musicbrainz_recordings_for_videos(conn, (video,)).values())
        reviews = recording_reviews.source_recording_reviews(conn, video)
        review = reviews[0] if reviews else None
    return {'relationships': rows, 'group_members': members, 'undo_batches': batches, 'works': compositions,
            'mix_context': mix, 'same_recording': same_recording, 'musicbrainz_recordings': recording_refs,
            'recording_review': review,
            'musicbrainz_works': {ref for ref, target in recording_reviews.musicbrainz_references(
                                      conn, 'work', work_ids=work_ids).items()
                                  if target in work_ids} if work_ids else set()}


def _head(conn, recording, kind, target, value):
    return conn.execute(f'''
        SELECT l.* FROM recording_relationships l
        WHERE l.recording_id=? AND l.kind=? AND l.{target}=? AND {CURRENT}
    ''', (recording, kind, value)).fetchone()


def require_revision_subject(conn, previous_id, recording_id, kind, work_id=None,
                             related_recording_id=None, version_group_id=None):
    import sqlite3
    if previous_id is None:
        return
    if not conn.execute(
        'SELECT 1 FROM recording_relationships p WHERE p.id=? AND p.recording_id=? AND p.kind=? '
        'AND p.work_id IS ? AND p.related_recording_id IS ? AND p.version_group_id IS ?',
        (previous_id, recording_id, kind, work_id, related_recording_id, version_group_id),
    ).fetchone():
        raise sqlite3.IntegrityError('Relationship revision changed its subject')


def _add(conn, recording, kind, target, value, status, evidence, change, now, *,
         source='user', matcher_version=None):
    previous = _head(conn, recording, kind, target, value)
    normalized_evidence = _normalize_evidence(evidence)
    work_ref = _work_reference_column(normalized_evidence)
    inf_group, inf_recorded = _inference_group_columns(normalized_evidence)
    old_evidence = relationship_evidence(conn, recording, previous['id']) if previous else {}
    is_work = target == 'work_id'
    old_refs = _reference_values(old_evidence) if is_work and previous and previous['status'] == 'accepted' else set()
    new_refs = _reference_values(normalized_evidence) if is_work and status == 'accepted' else set()
    if previous is not None:
        new_recording_evidence = (source == 'musicbrainz' and status == 'candidate'
                                  and old_evidence.get('recording_reference') != normalized_evidence.get('recording_reference'))
        # JSON arrays return as lists, while generated credits can use tuples.
        # Compare their stored form so an unchanged sweep creates no revision.
        refreshed_youtube_evidence = (source == 'youtube_album_track'
                                      and old_evidence != normalized_evidence)
        if (previous['status'] == status and old_refs == new_refs
                and not new_recording_evidence and not refreshed_youtube_evidence):
            return False
        # A groomer may revise its own conclusion when provider evidence changes.
        # A listener decision, or another source's decision, remains authoritative.
        if source != 'user' and (previous['source'] == 'user' or
                                 (previous['status'] != 'candidate' and previous['source'] != source)):
            return False
        if (refreshed_youtube_evidence and kind == 'version_group'
                and previous['source'] == 'youtube_album_track' and previous['status'] == status):
            conn.execute('''
                UPDATE recording_relationships
                SET work_reference=?, inference_group=?, inference_group_recorded=?,
                    matcher_version=?, observed_at=?, change_id=?
                WHERE id=?
            ''', (work_ref, inf_group, inf_recorded, matcher_version, now, change, previous['id']))
            _store_relationship_evidence(conn, recording, previous['id'], normalized_evidence)
            return status == 'accepted'
    target_values = {'work_id': None, 'related_recording_id': None, 'version_group_id': None, target: value}
    prev_id = previous['id'] if previous else None
    require_revision_subject(conn, prev_id, recording, kind, **target_values)
    rel_id = conn.execute(f'''
        INSERT INTO recording_relationships(recording_id,kind,{target},status,source,work_reference,
                                            inference_group,inference_group_recorded,
                                            matcher_version,observed_at,change_id,previous_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
    ''', (recording, kind, value, status, source, work_ref, inf_group, inf_recorded, matcher_version,
          now, change, prev_id)).lastrowid
    _store_relationship_evidence(conn, recording, rel_id, normalized_evidence)
    if old_refs != new_refs:
        _sync_work_references(conn, recording, value, old_refs - new_refs, new_refs - old_refs, now,
                              removed_source=previous['source'] if previous else source, added_source=source)
    affects_groups = kind in ('version_group', 'component_of', *WHOLE_RECORDING_KINDS)
    return affects_groups and (status == 'accepted' or bool(previous and previous['status'] == 'accepted'))


def prune_superseded_youtube_version_groups(conn):
    """Remove superseded automated youtube_album_track version-group revisions.

    Preserves all current rows, all user edits and their immediate undo
    predecessors, and all MusicBrainz relationship chains.
    """
    rows = conn.execute('''
        SELECT id, recording_id, kind, source, previous_id
        FROM recording_relationships
    ''').fetchall()
    by_id = {row['id']: row for row in rows}
    child_of = {row['previous_id']: row for row in rows if row['previous_id'] is not None}
    prune_ids = {
        row['id'] for row in rows
        if row['kind'] == 'version_group' and row['source'] == 'youtube_album_track'
        and (child := child_of.get(row['id'])) is not None
        and child['kind'] == 'version_group' and child['source'] == 'youtube_album_track'
    }
    if not prune_ids:
        return 0
    pruned_by_recording = {}
    for pid in prune_ids:
        pruned_by_recording.setdefault(by_id[pid]['recording_id'], set()).add(pid)
    relink = []
    for row in rows:
        if row['id'] in prune_ids or row['previous_id'] not in prune_ids:
            continue
        ancestor = row['previous_id']
        while ancestor in prune_ids:
            ancestor = by_id[ancestor]['previous_id']
        relink.append((ancestor, row['id']))
    deferred = conn.execute('PRAGMA defer_foreign_keys').fetchone()[0]
    conn.execute('PRAGMA defer_foreign_keys=ON')
    try:
        ordered = sorted(prune_ids)
        for batch in chunked(ordered):
            marks = in_placeholders(batch)
            conn.execute(f'DELETE FROM recording_relationships WHERE id IN ({marks})', batch)
        if relink:
            conn.executemany('UPDATE recording_relationships SET previous_id=? WHERE id=?', relink)
        if conn.execute('PRAGMA foreign_key_check(recording_relationships)').fetchone():
            raise RuntimeError('Foreign-key check failed after pruning superseded youtube_album_track rows')
        _prune_relationship_evidence(conn, pruned_by_recording)
    finally:
        conn.execute('PRAGMA defer_foreign_keys=' + str(int(deferred)))
    return len(prune_ids)


def prune_expired_revisions(conn, now, *, retention_seconds=UNDO_RETENTION_SECONDS, limit=512):
    """Trim superseded relationship revisions older than the 7-day undo window.

    Preserves every current leaf row and the immediate predecessor of any
    still-undoable current user batch. Relinks surviving children to their
    nearest surviving ancestor (or NULL) while enforcing foreign-key and
    root-uniqueness invariants.
    """
    cutoff = now - retention_seconds
    rows = conn.execute('''
        SELECT r.id, r.recording_id, r.previous_id, c.id AS child_id, c.source AS child_source,
               c.change_id AS child_change_id
        FROM recording_relationships r
        JOIN recording_relationships c ON c.previous_id = r.id
        WHERE c.observed_at < ?
        ORDER BY r.id
        LIMIT ?
    ''', (cutoff, limit + 1)).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    if not rows:
        return 0, False
    # If a multi-row current user batch straddles cutoff, keep all immediate
    # predecessors of that batch until the entire batch has aged past cutoff.
    user_batches = {row['child_change_id'] for row in rows if row['child_source'] == 'user'}
    protected_batches = set()
    if user_batches:
        for batch in chunked(sorted(user_batches)):
            marks = in_placeholders(batch)
            for item in conn.execute(f'''
                SELECT l.change_id
                FROM recording_relationships l
                WHERE l.change_id IN ({marks}) AND l.source='user'
                GROUP BY l.change_id
                HAVING MAX(l.observed_at) >= ?
                   AND NOT EXISTS (
                       SELECT 1 FROM recording_relationships b
                       JOIN recording_relationships n ON n.previous_id = b.id
                       WHERE b.change_id = l.change_id
                   )
            ''', (*batch, cutoff)):
                protected_batches.add(item[0])
    eligible = [row for row in rows
                if not (row['child_source'] == 'user' and row['child_change_id'] in protected_batches)]
    if not eligible:
        return 0, False
    prune_ids = {row['id'] for row in eligible}
    pruned_by_recording = {}
    for row in eligible:
        pruned_by_recording.setdefault(row['recording_id'], set()).add(row['id'])
    prev_of = {row['id']: row['previous_id'] for row in eligible}
    relink = []
    seen_children = set()
    for row in eligible:
        child_id = row['child_id']
        if child_id in prune_ids or child_id in seen_children:
            continue
        seen_children.add(child_id)
        ancestor = row['id']
        while ancestor in prune_ids:
            ancestor = prev_of[ancestor]
        relink.append((ancestor, child_id))
    deferred = conn.execute('PRAGMA defer_foreign_keys').fetchone()[0]
    conn.execute('PRAGMA defer_foreign_keys=ON')
    try:
        for batch in chunked(sorted(prune_ids)):
            marks = in_placeholders(batch)
            conn.execute(f'DELETE FROM recording_relationships WHERE id IN ({marks})', batch)
        if relink:
            conn.executemany('UPDATE recording_relationships SET previous_id=? WHERE id=?', relink)
        if conn.execute('PRAGMA foreign_key_check(recording_relationships)').fetchone():
            raise RuntimeError('Foreign-key check failed after pruning expired relationship revisions')
        _prune_relationship_evidence(conn, pruned_by_recording)
    finally:
        conn.execute('PRAGMA defer_foreign_keys=' + str(int(deferred)))
    return len(prune_ids), has_more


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
    worker_settings.increment(conn, REVISION)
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


def offer_musicbrainz_composition(conn, recording, candidate, now):
    scheme = 'musicbrainz'
    work_reference = candidate['work_reference']
    works = _referenced_works(conn, scheme, work_reference)
    if len(works) > 1:
        return
    work = next(iter(works)) if works else _work(conn, candidate['title'], None)
    _work_reference(conn, recording, work, scheme, work_reference, scheme, 'candidate', now)
    evidence = {**candidate, 'binding': 'Exact recording reference independently confirmed'}
    _add(conn, recording, 'performance_of', 'work_id', work, 'candidate', evidence, uuid4().hex, now,
         source=scheme, matcher_version=candidate['matcher_version'])


def accept_confirmed_musicbrainz_work(conn, recording, now):
    """Promote only an unambiguous whole-work suggestion for a verified exact recording."""
    from yt_playlist.util.musicbrainz_ids import PERFORMANCE_RELATION, WORK_MATCHER_VERSION

    candidates = conn.execute(f'''
        SELECT l.* FROM recording_relationships l
        WHERE l.recording_id=? AND l.kind='performance_of' AND {CURRENT}
    ''', (recording,)).fetchall()
    if len(candidates) != 1:
        return False
    candidate = candidates[0]
    if (candidate['status'] != 'candidate' or candidate['source'] != 'musicbrainz'
            or candidate['matcher_version'] != WORK_MATCHER_VERSION):
        return False
    evidence = relationship_evidence(conn, recording, candidate['id'])
    reference = evidence.get('recording_reference')
    work_reference = evidence.get('work_reference')
    if (evidence.get('scheme') != 'musicbrainz' or evidence.get('relation') != PERFORMANCE_RELATION
            or not reference or not work_reference or not _has_recording_reference(conn, recording, reference)
            or recording_reviews.reference_conflicts(conn, recording, reference)
            or set(evidence.get('attributes') or ()) & {'medley', 'partial'}):
        return False
    if not conn.execute('''
        SELECT 1 FROM recording_identifiers
        WHERE recording_id=? AND work_id=? AND scheme='musicbrainz' AND entity_type='work'
          AND value=? AND source='musicbrainz' AND status='candidate'
    ''', (recording, candidate['work_id'], work_reference)).fetchone():
        return False
    if _referenced_works(conn, 'musicbrainz', work_reference) - {candidate['work_id']}:
        return False
    group = f"work:{candidate['work_id']}"
    membership = _head(conn, recording, 'version_group', 'version_group_id', group)
    if membership and membership['status'] != 'candidate':
        return False
    accepted = {**evidence, 'confirmation': 'Exact MusicBrainz recording independently confirmed'}
    change = uuid4().hex
    _add(conn, recording, 'performance_of', 'work_id', candidate['work_id'], 'accepted',
         accepted, change, now, source='musicbrainz', matcher_version=candidate['matcher_version'])
    return _add(conn, recording, 'version_group', 'version_group_id', group, 'accepted',
                accepted, change, now, source='musicbrainz', matcher_version=candidate['matcher_version'])


def accept_supported_work(conn, recording, candidate, now):
    """Accept a song-level work corroborated by attributable source metadata.

    The candidate MusicBrainz recording IDs remain candidates. This operation
    never authorizes exact-source substitution or recording reassociation.
    """
    from yt_playlist.util.musicbrainz_ids import SUPPORTED_WORK_MATCHERS

    matcher = candidate.get('matcher_version')
    if matcher not in SUPPORTED_WORK_MATCHERS or not candidate.get('support'):
        return False
    reference = candidate['work_reference']
    works = _referenced_works(conn, 'musicbrainz', reference)
    if len(works) > 1:
        return False
    work = next(iter(works)) if works else None
    if work is None:
        prior = conn.execute(f'''
            SELECT l.work_id FROM recording_relationships l
            WHERE l.recording_id=? AND l.kind='performance_of'
              AND l.source='musicbrainz' AND l.matcher_version IN (?,?)
              AND l.work_reference=? AND {CURRENT}
        ''', (recording, *SUPPORTED_WORK_MATCHERS, reference)).fetchone()
        work = prior['work_id'] if prior else None
    current = conn.execute(f'''
        SELECT l.work_id,l.status,l.source,l.matcher_version FROM recording_relationships l
        WHERE l.recording_id=? AND l.kind='performance_of' AND {CURRENT}
    ''', (recording,)).fetchall()
    if any((row['status'] == 'accepted' and row['work_id'] != work)
           or (row['status'] in ('rejected', 'withdrawn')
               and (row['source'] != 'musicbrainz'
                    or row['matcher_version'] not in SUPPORTED_WORK_MATCHERS))
           for row in current):
        return False
    if work is None:
        work = _work(conn, candidate['title'], None)
    group = f'work:{work}'
    membership = _head(conn, recording, 'version_group', 'version_group_id', group)
    if (membership and membership['status'] in ('rejected', 'withdrawn')
            and (membership['source'] != 'musicbrainz'
                 or membership['matcher_version'] not in SUPPORTED_WORK_MATCHERS)):
        return False
    evidence = {**candidate, 'binding': 'Source metadata corroborates the composition',
                'exact_recording': 'unresolved'}
    change = uuid4().hex
    changed = _add(conn, recording, 'performance_of', 'work_id', work, 'accepted', evidence,
                   change, now, source='musicbrainz', matcher_version=matcher)
    changed |= _add(conn, recording, 'version_group', 'version_group_id', group, 'accepted',
                    evidence, change, now, source='musicbrainz',
                    matcher_version=matcher)
    return changed


def sync_supported_work(conn, recording, candidate, now):
    """Replace only our own stale work conclusion; keep listener decisions."""
    from yt_playlist.util.musicbrainz_ids import SUPPORTED_WORK_MATCHERS

    current = conn.execute(f'''
        SELECT l.* FROM recording_relationships l
        WHERE l.recording_id=? AND l.kind='performance_of' AND l.status='accepted'
          AND l.source='musicbrainz' AND l.matcher_version IN (?,?) AND {CURRENT}
    ''', (recording, *SUPPORTED_WORK_MATCHERS)).fetchall()
    changed = False
    ev_doc = recording_evidence(conn, recording) if current else {}
    for row in current:
        evidence = dict(ev_doc.get(str(row['id'])) or {})
        proof = {key: value for key, value in evidence.items()
                 if key not in ('binding', 'exact_recording')}
        if candidate and proof == candidate:
            continue
        reason = {**evidence, 'withdrawal': 'Provider or catalog evidence changed'}
        change = uuid4().hex
        _add(conn, recording, 'performance_of', 'work_id', row['work_id'], 'withdrawn',
             reason, change, now, source='musicbrainz', matcher_version=row['matcher_version'])
        group = f"work:{row['work_id']}"
        membership = _head(conn, recording, 'version_group', 'version_group_id', group)
        if (membership and membership['status'] == 'accepted' and membership['source'] == 'musicbrainz'
                and membership['matcher_version'] in SUPPORTED_WORK_MATCHERS):
            changed |= _add(conn, recording, 'version_group', 'version_group_id', group, 'withdrawn',
                            reason, change, now, source='musicbrainz',
                            matcher_version=membership['matcher_version'])
        changed = True
    if candidate:
        changed |= accept_supported_work(conn, recording, candidate, now)
    return changed


def link(conn, recording, *, now, kind='version_group', other=None, group=None, work_id=None,
         title=None, reason=None, scheme=None, work_reference=None):
    change = uuid4().hex
    evidence = {'reason': (reason or '').strip() or 'Confirmed on Track Info'}
    changed = False
    if kind in ('performance_of', 'component_of'):
        scheme = (scheme or '').strip().casefold()
        work_reference = (work_reference or '').strip()
        if bool(scheme) != bool(work_reference) or len(scheme) > 80 or len(work_reference) > 500:
            raise ValueError('Enter both the identifier scheme and the composition reference.')
        if scheme:
            matches = _referenced_works(conn, scheme, work_reference)
            if len(matches) > 1 or (matches and work_id is not None and work_id not in matches):
                raise ValueError('This identifier already refers to a different local composition.')
            if matches:
                work_id = next(iter(matches))
        work_id = _work(conn, title, work_id)
        if scheme:
            evidence.update(scheme=scheme, work_reference=work_reference)
        current = _head(conn, recording, kind, 'work_id', work_id)
        if current and current['status'] == 'accepted':
            previous_refs = _reference_values(relationship_evidence(conn, recording, current['id']))
            if extra_refs := previous_refs - _reference_values(evidence):
                evidence['work_references'] = sorted(extra_refs)
        changed = _add(conn, recording, kind, 'work_id', work_id, 'accepted', evidence, change, now)
        if kind == 'performance_of':
            changed |= _add(conn, recording, 'version_group', 'version_group_id', f'work:{work_id}',
                            'accepted', evidence, change, now)
    else:
        if kind not in (*RECORDING_KINDS, 'version_group') or other == recording or other is None:
            raise ValueError('Choose a different recording and a relationship.')
        if kind not in ('samples', 'references'):
            inferred = group is None and kind in WHOLE_RECORDING_KINDS
            group = recording_versions.link_group(conn, other, group, follows_composition=inferred)
            if group is None:
                raise ValueError('Choose one of the other recording’s version groups.')
            if kind in WHOLE_RECORDING_KINDS:
                changed = _add(conn, recording, kind, 'related_recording_id', other, 'accepted',
                               {**evidence, 'inference_group': group if inferred else None}, change, now)
            for member in (other, recording):
                changed |= _add(conn, member, 'version_group', 'version_group_id', group,
                                'accepted', evidence, change, now)
        else:
            _add(conn, recording, kind, 'related_recording_id', other, 'accepted', evidence, change, now)
    if changed:
        _changed(conn)


def revise(conn, recording, relationship, action, *, now, reason=None):
    row = conn.execute(f'''SELECT l.* FROM recording_relationships l JOIN recordings r ON r.id=l.recording_id
                          WHERE l.id=? AND COALESCE(r.redirect_recording_id,r.id)=? AND {CURRENT}''',
                       (relationship, recording)).fetchone()
    if row is None:
        raise ValueError('This relationship has changed. Refresh and try again.')
    prior_evidence = _reviewable_work_evidence(conn, recording, row)
    if prior_evidence is None:
        raise ValueError('The supporting recording reference has changed. Review the current evidence.')
    kind = row['kind']
    status = {'accept': 'accepted', 'reject': 'rejected', 'unlink': 'withdrawn', 'split': 'withdrawn'}.get(action)
    if (status is None or (action in ('accept', 'reject') and row['status'] != 'candidate')
            or (action in ('unlink', 'split') and row['status'] != 'accepted')
            or (action == 'split' and kind != 'version_group')):
        raise ValueError('That action is unavailable for this relationship.')
    target = next(field for field in TARGETS if row[field] is not None)
    change = uuid4().hex
    evidence = {**prior_evidence, 'decision': action}
    if reason and reason.strip():
        evidence['decision_reason'] = reason.strip()
    if action == 'accept' and kind in WHOLE_RECORDING_KINDS:
        other = resolve_recording(conn, row['related_recording_id'])
        group = recording_versions.link_group(conn, other, None, follows_composition=True)
        evidence['inference_group'] = group
    changed = _add(conn, row['recording_id'], kind, target, row[target], status, evidence, change, now,
                   matcher_version=row['matcher_version'])
    if action == 'unlink' and kind == 'performance_of':
        group = f"work:{row['work_id']}"
        membership = _head(conn, row['recording_id'], 'version_group', 'version_group_id', group)
        if membership and conn.execute('''
            SELECT 1 FROM recording_relationships WHERE recording_id=? AND kind='performance_of'
              AND work_id=? AND change_id=? AND status='accepted'
        ''', (row['recording_id'], row['work_id'], membership['change_id'])).fetchone():
            changed |= _add(conn, row['recording_id'], 'version_group', 'version_group_id', group,
                            'withdrawn', evidence, change, now)
    if action == 'unlink' and kind in RECORDING_KINDS and kind not in ('samples', 'references'):
        for group in recording_versions.groups_for_recording(conn, recording):
            membership = _head(conn, row['recording_id'], 'version_group', 'version_group_id', group)
            if membership and membership['change_id'] == row['change_id']:
                changed |= _add(conn, row['recording_id'], 'version_group', 'version_group_id', group,
                                'withdrawn', evidence, change, now)
    if action == 'split':
        changed |= _add(conn, recording, kind, target, 'manual:' + uuid4().hex, 'accepted', evidence, change, now)
    if action == 'accept' and kind == 'performance_of':
        changed |= _add(conn, recording, 'version_group', 'version_group_id', f"work:{row['work_id']}",
                        'accepted', evidence, change, now)
    if action == 'accept' and kind in WHOLE_RECORDING_KINDS and group is not None:
        for member in (other, recording):
            changed |= _add(conn, member, 'version_group', 'version_group_id', group,
                            'accepted', evidence, change, now)
    if changed:
        _changed(conn)


def undo(conn, recording, batch, *, now):
    rows = conn.execute(f'''
        SELECT l.*,p.id AS previous_rel_id,p.status AS previous_status,({CURRENT}) AS current
        FROM recording_relationships l LEFT JOIN recording_relationships p ON p.id=l.previous_id
        WHERE l.change_id=? AND l.source='user' ORDER BY l.id
    ''', (batch,)).fetchall()
    if (not rows
            or max(row['observed_at'] for row in rows) < now - UNDO_RETENTION_SECONDS
            or not any(recording in (resolve_recording(conn, row['recording_id']),
                                     resolve_recording(conn, row['related_recording_id'])) for row in rows)
            or not all(row['current'] for row in rows)):
        raise ValueError('This change can no longer be undone.')
    change, changed = uuid4().hex, False
    ev_cache = {}
    for row in rows:
        target = next(field for field in TARGETS if row[field] is not None)
        evidence = relationship_evidence(
            conn, row['recording_id'], row['previous_rel_id'] or row['id'], cache=ev_cache,
        )
        evidence['undo'] = batch
        changed |= _add(conn, row['recording_id'], row['kind'], target, row[target],
                        row['previous_status'] or 'withdrawn', evidence, change, now,
                        matcher_version=row['matcher_version'])
    if changed:
        _changed(conn)
