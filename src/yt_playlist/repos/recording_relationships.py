"""Local composition and version relationships. All edits run in the caller's transaction."""
import json
from collections import defaultdict
from uuid import uuid4

from yt_playlist.core.action_policy import UNDO_RETENTION_SECONDS
from yt_playlist.util.version_policy import VersionSelection

from yt_playlist.repos import worker_settings
from yt_playlist.repos import recommendation_invalidation
from yt_playlist.repos.catalog_keys import resolve_recording
from yt_playlist.core.sql import chunked, fetch_in_chunks, in_placeholders


REVISION = 'recording_relationship_revision'
RECORDING_KINDS = ('live_of', 'remix_of', 'edit_of', 'alternate_take_of', 'cover_of', 'samples', 'references')
WHOLE_RECORDING_KINDS = RECORDING_KINDS[:5]
TARGETS = ('work_id', 'related_recording_id', 'version_group_id')
CURRENT = 'NOT EXISTS (SELECT 1 FROM recording_relationships n WHERE n.previous_id=l.id)'
CURRENT_IDS = f'SELECT l.id FROM recording_relationships l WHERE {CURRENT}'
ACCEPTED_GROUP = f"l.kind='version_group' AND l.status='accepted' AND {CURRENT}"
# Persisted association-history identifier; retain its installed spelling.
SOURCE_REVIEW_ORIGIN = 'musicbrainz_upload_review'
RECORDING_REFERENCE_CONFLICT = 'An existing recording reference conflicts with this lookup.'


def recording_for_video(conn, video, *, local_id=None):
    if local_id is None:
        row = conn.execute('SELECT recording_id FROM track_sources WHERE video_id=?', (video,)).fetchone()
    else:
        row = conn.execute("SELECT recording_id FROM track_sources WHERE source_type='local' AND local_id=? "
                           "AND library_origin='local_music'", (local_id,)).fetchone()
    if row is None:
        raise ValueError('Choose a track in your catalog.')
    return resolve_recording(conn, row[0])


def _member_tracks(conn, keys):
    if not keys:
        return []
    placeholders = in_placeholders(keys)
    return [dict(row) for row in conn.execute(f'''
        WITH members AS (SELECT id,title,artist FROM recordings
            WHERE identity_key IN ({placeholders}) AND redirect_recording_id IS NULL),
        ranked_sources AS (
            SELECT s.recording_id,s.source_type,s.local_id,s.video_id,
                ROW_NUMBER() OVER (PARTITION BY s.recording_id,s.source_type
                    ORDER BY s.effective_available IS 0,s.id) AS position
            FROM track_sources s JOIN members m ON m.id=s.recording_id
            WHERE s.source_type='youtube' OR (s.source_type='local' AND s.library_origin='local_music')
        )
        SELECT r.id,r.title,r.artist,local.local_id,youtube.video_id
        FROM members r
        LEFT JOIN ranked_sources local ON local.recording_id=r.id AND local.source_type='local' AND local.position=1
        LEFT JOIN ranked_sources youtube ON youtube.recording_id=r.id AND youtube.source_type='youtube' AND youtube.position=1
        ORDER BY r.title COLLATE NOCASE,r.id
    ''', keys)]


def _target_recordings_cte(count=1):
    if count == 1:
        return (
            'target_recordings(id) AS MATERIALIZED ('
            'SELECT id FROM recordings WHERE id=? AND redirect_recording_id IS NULL '
            'UNION ALL '
            'SELECT id FROM recordings WHERE redirect_recording_id=?'
            ')'
        )
    marks = in_placeholders(count)
    return (
        'target_recordings(id) AS MATERIALIZED ('
        f'SELECT id FROM recordings WHERE id IN ({marks}) AND redirect_recording_id IS NULL '
        'UNION ALL '
        f'SELECT id FROM recordings WHERE redirect_recording_id IN ({marks})'
        ')'
    )


def _musicbrainz_references(conn, entity, references=None, work_ids=None):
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


def _exact_musicbrainz_sources(conn, field, values):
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
    confirmed = _musicbrainz_references(conn, 'recording', {row['value'] for row in rows})
    return [row for row in rows if confirmed.get(row['value']) == row['target']]


def musicbrainz_recordings_for_videos(conn, videos):
    return {video: reference for video, reference, _ in _exact_musicbrainz_sources(conn, 'input_video_id', videos)}


def musicbrainz_targets_for_sources(conn, references):
    """Return recording targets backed by a confirmed, exact YouTube source reference."""
    return {reference: target for _, reference, target in _exact_musicbrainz_sources(conn, 'value', references)}


def available_musicbrainz_sources(conn, references):
    exact = {row['input_video_id']: row['value']
             for row in _exact_musicbrainz_sources(conn, 'value', references)}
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
    sources = _exact_musicbrainz_sources(conn, 'value', (recording_reference,))
    exact = sources[0]['target'] if sources else None
    work = (_musicbrainz_references(conn, 'work', (work_reference,)).get(work_reference)
            if work_reference else None)
    group = f'work:{work}'
    keys = ([key for key, groups in _group_memberships(conn, only_groups=(group,))[0].items()
             if group in groups] if work else [])
    versions = [{**row, 'same_recording': False}
                for row in _member_tracks(conn, keys) if row['video_id'] and row['id'] != exact]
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


def detail(conn, video, *, include_musicbrainz=False, include_works=True, local_id=None, now=None):
    recording = recording_for_video(conn, video, local_id=local_id)
    rows = [dict(row) for row in conn.execute(f'''
        WITH {_target_recordings_cte()},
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
    groups = _groups(conn, recording)
    members = {group: [] for group in groups}
    work_ids = set()
    if groups:
        memberships, composition_groups = _group_memberships(conn, only_groups=groups)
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
        members[group] = _member_tracks(conn, keys)
    rows = [{**row, 'evidence': evidence} for row in rows
            if (evidence := _reviewable_work_evidence(conn, recording, row)) is not None]
    batch_cutoff = (now - UNDO_RETENTION_SECONDS,) if now is not None else ()
    having_recent = ' HAVING MAX(l.observed_at) >= ?' if now is not None else ''
    batches = [row[0] for row in conn.execute(f'''
        WITH {_target_recordings_cte()}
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
        recording_refs = set(musicbrainz_recordings_for_videos(conn, (video,)).values())
        reviews = _source_recording_reviews(conn, video)
        review = reviews[0] if reviews else None
    return {'relationships': rows, 'group_members': members, 'undo_batches': batches, 'works': compositions,
            'mix_context': mix, 'same_recording': same_recording, 'musicbrainz_recordings': recording_refs,
            'recording_review': review,
            'musicbrainz_works': {ref for ref, target in _musicbrainz_references(
                                      conn, 'work', work_ids=work_ids).items()
                                  if target in work_ids} if work_ids else set()}


def revision(conn):
    return worker_settings.read(conn, REVISION, '0')


def policy(conn, *, destination=()):
    return {'confirmed_memberships': _group_memberships(conn)[0], 'destination_recordings': list(destination),
            'membership_revision': revision(conn)}


def compatible_album_track_groups(conn, groups, *, scoped=False):
    """Constrain provider album matches by the accepted composition relationships.

    Matching release metadata cannot override different confirmed whole works,
    or turn a component of a work into a performance of that whole work. Apply
    this both when deriving links and when reading existing automatic links, so
    a listener correction takes effect before the next catalog sweep.
    """
    if not groups:
        return {}
    works, components = defaultdict(set), set()
    separated = defaultdict(set)
    # A changed matcher/group ID must not bypass an earlier listener split.
    # Use the retained relationship history to identify the separated peers;
    # an undo changes the current decision and removes this restriction.
    if scoped:
        all_recordings = sorted({recording for recordings in groups.values() for recording in recordings})
        for batch in chunked(all_recordings):
            cte = _target_recordings_cte(len(batch))
            params = batch + batch
            for recording, peer in conn.execute(f'''
                WITH {cte}, splits AS MATERIALIZED (
                    SELECT l.recording_id,l.version_group_id
                    FROM target_recordings tr
                    CROSS JOIN recording_relationships l ON l.recording_id=tr.id
                    WHERE l.kind='version_group' AND l.source='user'
                      AND l.status IN ('withdrawn','rejected') AND {CURRENT}
                )
                SELECT COALESCE(a.redirect_recording_id,a.id),COALESCE(b.redirect_recording_id,b.id)
                FROM splits l CROSS JOIN recordings a ON a.id=l.recording_id
                CROSS JOIN recording_relationships prior ON prior.version_group_id=l.version_group_id
                  AND prior.kind='version_group' AND prior.status='accepted'
                JOIN recordings b ON b.id=prior.recording_id
                WHERE a.id<>b.id
            ''', params):
                if recording != peer:
                    separated[recording].add(peer)
            for recording, kind, work in conn.execute(f'''
                WITH {cte}
                SELECT COALESCE(r.redirect_recording_id,r.id),l.kind,l.work_id
                FROM target_recordings tr
                CROSS JOIN recording_relationships l ON l.recording_id=tr.id
                JOIN recordings r ON r.id=l.recording_id
                WHERE l.kind IN ('performance_of','component_of') AND l.status='accepted' AND {CURRENT}
            ''', params):
                if kind == 'component_of':
                    components.add(recording)
                else:
                    works[recording].add(work)
    else:
        for recording, peer in conn.execute(f'''
            WITH heads AS MATERIALIZED ({CURRENT_IDS}), splits AS MATERIALIZED (
                SELECT l.recording_id,l.version_group_id
                FROM heads CROSS JOIN recording_relationships l ON l.id=heads.id
                WHERE l.kind='version_group' AND l.source='user'
                  AND l.status IN ('withdrawn','rejected')
            )
            SELECT COALESCE(a.redirect_recording_id,a.id),COALESCE(b.redirect_recording_id,b.id)
            FROM splits l CROSS JOIN recordings a ON a.id=l.recording_id
            CROSS JOIN recording_relationships prior ON prior.version_group_id=l.version_group_id
              AND prior.kind='version_group' AND prior.status='accepted'
            JOIN recordings b ON b.id=prior.recording_id
            WHERE a.id<>b.id
        '''):
            if recording != peer:
                separated[recording].add(peer)
        for recording, kind, work in conn.execute(f'''
            WITH heads AS MATERIALIZED ({CURRENT_IDS})
            SELECT COALESCE(r.redirect_recording_id,r.id),l.kind,l.work_id
            FROM heads CROSS JOIN recording_relationships l ON l.id=heads.id
            JOIN recordings r ON r.id=l.recording_id
            WHERE l.kind IN ('performance_of','component_of') AND l.status='accepted'
        '''):
            if kind == 'component_of':
                components.add(recording)
            else:
                works[recording].add(work)
    compatible = {}
    for group, recordings in groups.items():
        members = {recording for recording in recordings - components
                   if separated[recording].isdisjoint(recordings)}
        compositions = {work for recording in members for work in works[recording]}
        if members and len(compositions) <= 1:
            compatible[group] = members
    return compatible


def _group_memberships(conn, *, only_groups=None):
    direct, withdrawn, components = defaultdict(set), defaultdict(set), set()
    album_groups, keys = defaultdict(set), {}
    scoped = only_groups is not None
    if scoped:
        seed = {group for group in only_groups if group}
        if not seed:
            return {}, {}

        def _consume(rows):
            found = set()
            for recording, key, group, kind, status, source in rows:
                found.add(recording)
                if kind == 'component_of':
                    components.add(key)
                elif status == 'accepted' and source == 'youtube_album_track':
                    album_groups[group].add(recording)
                    keys[recording] = key
                else:
                    (direct if status == 'accepted' else withdrawn)[key].add(group)
            return found

        def _load_groups(group_ids):
            found = set()
            ordered = sorted(group_ids)
            for batch in chunked(ordered):
                marks = in_placeholders(batch)
                found |= _consume(conn.execute(f'''
                    SELECT active.id,active.identity_key,l.version_group_id,l.kind,l.status,l.source
                    FROM recording_relationships l
                    JOIN recordings source ON source.id=l.recording_id
                    JOIN recordings active ON active.id=COALESCE(source.redirect_recording_id,source.id)
                    WHERE l.kind='version_group' AND l.version_group_id IN ({marks})
                      AND l.status IN ('accepted','withdrawn') AND {CURRENT}
                ''', batch))
            return found

        def _load_recordings(recording_ids):
            ordered = sorted(recording_ids)
            for batch in chunked(ordered):
                cte = _target_recordings_cte(len(batch))
                _consume(conn.execute(f'''
                    WITH {cte}
                    SELECT active.id,active.identity_key,l.version_group_id,l.kind,l.status,l.source
                    FROM target_recordings tr
                    CROSS JOIN recording_relationships l ON l.recording_id=tr.id
                    JOIN recordings source ON source.id=l.recording_id
                    JOIN recordings active ON active.id=COALESCE(source.redirect_recording_id,source.id)
                    WHERE (l.kind='version_group' AND l.status IN ('accepted','withdrawn')
                           OR l.kind='component_of' AND l.status='accepted')
                      AND {CURRENT}
                ''', batch + batch))

        seen_groups = set(seed)
        seen_recordings = _load_groups(seed)
        if seen_recordings:
            _load_recordings(seen_recordings)
        extra_groups = {
            group for groups_set in direct.values() for group in groups_set
            if group.startswith(('manual:', 'work:')) and group not in seen_groups
        }
        if extra_groups:
            seen_groups |= extra_groups
            extra_recordings = _load_groups(extra_groups) - seen_recordings
            if extra_recordings:
                _load_recordings(extra_recordings)
                seen_recordings |= extra_recordings
    else:
        seen_recordings = None
        # Find heads through the covering previous_id index before reading evidence-
        # heavy history rows or recording metadata. Only current decisions are needed.
        for recording, key, group, kind, status, source in conn.execute(f'''
            WITH heads AS MATERIALIZED ({CURRENT_IDS})
            SELECT active.id,active.identity_key,l.version_group_id,l.kind,l.status,l.source
            FROM heads CROSS JOIN recording_relationships l ON l.id=heads.id
            JOIN recordings source ON source.id=l.recording_id
            JOIN recordings active ON active.id=COALESCE(source.redirect_recording_id,source.id)
            WHERE (l.kind='version_group' AND l.status IN ('accepted','withdrawn')
                   OR l.kind='component_of' AND l.status='accepted')
        '''):
            if kind == 'component_of':
                components.add(key)
            elif status == 'accepted' and source == 'youtube_album_track':
                album_groups[group].add(recording)
                keys[recording] = key
            else:
                (direct if status == 'accepted' else withdrawn)[key].add(group)
    for group, recordings in compatible_album_track_groups(conn, album_groups, scoped=scoped).items():
        for recording in recordings:
            direct[keys[recording]].add(group)
    if not direct:
        return {}, {}

    # A typed whole-recording link can attach its earlier manual group to a later named composition.
    # Only direct composition memberships support this inference, so overlapping groups cannot bridge works.
    work_groups = defaultdict(set)
    kinds = in_placeholders(WHOLE_RECORDING_KINDS)
    if scoped:
        link_rows = []
        ordered = sorted(seen_recordings)
        for batch in chunked(ordered):
            cte = _target_recordings_cte(len(batch))
            link_rows.extend(conn.execute(f'''
                WITH {cte}
                SELECT DISTINCT a.identity_key,b.identity_key,
                       COALESCE(json_extract(l.evidence,'$.inference_group'),g.version_group_id)
                FROM target_recordings tr
                CROSS JOIN recording_relationships l ON l.recording_id=tr.id
                JOIN recordings source ON source.id=l.recording_id
                JOIN recordings target ON target.id=l.related_recording_id
                JOIN recordings a ON a.id=COALESCE(source.redirect_recording_id,source.id)
                JOIN recordings b ON b.id=COALESCE(target.redirect_recording_id,target.id)
                LEFT JOIN recording_relationships g ON g.change_id=l.change_id AND g.kind='version_group'
                  AND g.status='accepted' AND json_type(l.evidence,'$.inference_group') IS NULL
                WHERE l.kind IN ({kinds}) AND l.status='accepted' AND {CURRENT}
            ''', [*batch, *batch, *WHOLE_RECORDING_KINDS]))
    else:
        link_rows = conn.execute(f'''
            WITH heads AS MATERIALIZED ({CURRENT_IDS})
            SELECT DISTINCT a.identity_key,b.identity_key,
                   COALESCE(json_extract(l.evidence,'$.inference_group'),g.version_group_id)
            FROM heads CROSS JOIN recording_relationships l ON l.id=heads.id
            JOIN recordings source ON source.id=l.recording_id
            JOIN recordings target ON target.id=l.related_recording_id
            JOIN recordings a ON a.id=COALESCE(source.redirect_recording_id,source.id)
            JOIN recordings b ON b.id=COALESCE(target.redirect_recording_id,target.id)
            LEFT JOIN recording_relationships g ON g.change_id=l.change_id AND g.kind='version_group'
              AND g.status='accepted' AND json_type(l.evidence,'$.inference_group') IS NULL
            WHERE l.kind IN ({kinds}) AND l.status='accepted'
        ''', WHOLE_RECORDING_KINDS)
    for subject, related, group in link_rows:
        if (not group or not group.startswith('manual:') or subject == related
                or subject in components or related in components
                or group not in direct.get(subject, ()) or group not in direct.get(related, ())):
            continue
        for key in (subject, related):
            groups = direct[key]
            if sum(value.startswith('manual:') for value in groups) == 1:
                work_groups[group].update(value for value in groups if value.startswith('work:'))

    composition_groups = {group: next(iter(works)) for group, works in work_groups.items() if len(works) == 1}
    memberships = {}
    for key, groups in direct.items():
        inferred = {composition_groups[group] for group in groups if group in composition_groups}
        groups = groups | (inferred - withdrawn.get(key, set()))
        memberships[key] = sorted(groups)
    return memberships, composition_groups


def exclusion_videos(conn, selected, versions):
    selection = VersionSelection(versions, existing=selected)
    blocked = [key for key in selection.memberships if not selection.permits(key)]
    result = set()
    for page in chunked(blocked):
        marks = in_placeholders(page)
        result.update(row[0] for row in conn.execute(f'''
            SELECT s.video_id FROM track_sources s JOIN recordings r ON r.id=s.recording_id
            JOIN recordings active ON active.id=COALESCE(r.redirect_recording_id,r.id)
            WHERE active.identity_key IN ({marks}) AND s.video_id IS NOT NULL
        ''', page))
    return result


def _head(conn, recording, kind, target, value):
    return conn.execute(f'''
        SELECT l.* FROM recording_relationships l
        WHERE l.recording_id=? AND l.kind=? AND l.{target}=? AND {CURRENT}
    ''', (recording, kind, value)).fetchone()


def _add(conn, recording, kind, target, value, status, evidence, change, now, *,
         source='user', matcher_version=None):
    previous = _head(conn, recording, kind, target, value)
    serialized_evidence = json.dumps(evidence, sort_keys=True)
    old_evidence = json.loads(previous['evidence']) if previous else {}
    is_work = target == 'work_id'
    old_refs = _reference_values(old_evidence) if is_work and previous and previous['status'] == 'accepted' else set()
    new_refs = _reference_values(evidence) if is_work and status == 'accepted' else set()
    if previous is not None:
        new_recording_evidence = (source == 'musicbrainz' and status == 'candidate'
                                  and old_evidence.get('recording_reference') != evidence.get('recording_reference'))
        # JSON arrays return as lists, while generated credits can use tuples.
        # Compare their stored form so an unchanged sweep creates no revision.
        refreshed_youtube_evidence = (source == 'youtube_album_track'
                                      and json.dumps(old_evidence, sort_keys=True) != serialized_evidence)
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
                SET evidence=?, matcher_version=?, observed_at=?, change_id=?
                WHERE id=?
            ''', (serialized_evidence, matcher_version, now, change, previous['id']))
            return status == 'accepted'
    conn.execute(f'''
        INSERT INTO recording_relationships(recording_id,kind,{target},status,source,evidence,
                                            matcher_version,observed_at,change_id,previous_id)
        VALUES (?,?,?,?,?,?,?,?,?,?)
    ''', (recording, kind, value, status, source, serialized_evidence, matcher_version,
          now, change, previous['id'] if previous else None))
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
        SELECT id, kind, source, previous_id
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
        SELECT r.id, r.previous_id, c.id AS child_id, c.source AS child_source,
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
    finally:
        conn.execute('PRAGMA defer_foreign_keys=' + str(int(deferred)))
    return len(prune_ids), has_more


def _groups(conn, recording):
    return [row[0] for row in conn.execute(f'''
        WITH {_target_recordings_cte()}
        SELECT DISTINCT l.version_group_id FROM target_recordings tr
        CROSS JOIN recording_relationships l ON l.recording_id=tr.id
        WHERE {ACCEPTED_GROUP}
        ORDER BY l.version_group_id
    ''', (recording, recording))]


def _link_group(conn, recording, group, *, follows_composition):
    groups = _groups(conn, recording)
    if group is not None:
        if group not in groups:
            raise ValueError('Choose an existing group for the other recording.')
        return group

    aliases = _group_memberships(conn)[1] if len(groups) > 1 else {}
    choices = [value for value in groups if aliases.get(value) not in groups]
    if len(choices) > 1:
        return None
    if choices:
        selected = choices[0]
        if not follows_composition or not selected.startswith('work:'):
            return selected
        # The typed link persists across corrections to the target's composition.
        for value in groups:
            if aliases.get(value) == selected:
                return value
    return 'manual:' + uuid4().hex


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
    if previous != target and (_groups(conn, previous) or _groups(conn, target)):
        _changed(conn)


def set_mix_context(conn, video, mix):
    if mix not in (None, 'mixed', 'unmixed'):
        raise ValueError('Choose a source mix context.')
    previous = conn.execute('SELECT mix_context FROM track_sources WHERE video_id=?', (video,)).fetchone()
    updated = conn.execute('''
        UPDATE track_sources SET mix_context=?,
            metadata_corrected_fields=json_patch(metadata_corrected_fields,'{"mix_context":1}')
        WHERE video_id=? AND (mix_context IS NOT ? OR metadata_corrected_fields->>'mix_context' IS NULL)
    ''', (mix, video, mix))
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
        SELECT l.evidence FROM recording_relationships l WHERE l.recording_id=? AND l.work_id=?
          AND l.status='accepted' AND {CURRENT}
    ''', (recording, work))
    return {ref for (evidence,) in rows for ref in _reference_values(json.loads(evidence))}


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


def _source_recording_reviews(conn, video):
    return [dict(row) for row in conn.execute('''
        SELECT id,recording_id,value,source,COALESCE(review_disposition,'confirmed') AS disposition
        FROM recording_identifiers WHERE scheme='musicbrainz' AND entity_type='recording'
          AND source IN ('user','audio_verified') AND input_video_id=?
          AND (review_disposition IN ('confirmed','unlinked') OR (review_disposition IS NULL AND status='accepted'))
        ORDER BY id DESC LIMIT 2
    ''', (video,))]


def youtube_link_unlinked(conn, video):
    """An explicit unlink also vetoes a saved local/YouTube audio association."""
    reviews = _source_recording_reviews(conn, video)
    return bool(reviews and reviews[0]['disposition'] == 'unlinked')


def _reference_conflicts(conn, recording, reference):
    identifiers = conn.execute('''
        SELECT recording_id,value,status FROM recording_identifiers
        WHERE scheme='musicbrainz' AND entity_type='recording'
        AND status IN ('accepted','conflicting') AND (value=? OR recording_id=? OR recording_id IN
             (SELECT id FROM recordings WHERE redirect_recording_id=?))
    ''', (reference, recording, recording))
    return any(status == 'conflicting' or resolve_recording(conn, r) != recording or value != reference
               for r, value, status in identifiers)


def _ensure_musicbrainz_recording_consistent(conn, recording, reference):
    if _reference_conflicts(conn, recording, reference):
        raise ValueError(RECORDING_REFERENCE_CONFLICT)


def _other_youtube_sources(conn, recording, video):
    return [row[0] for row in conn.execute(
        'SELECT video_id FROM track_sources WHERE recording_id=? AND video_id<>?', (recording, video))]


def _separate_source_recording(conn, recording, video, now, *, reference=None):
    # An earlier association can leave the YouTube source's original recording
    # available, with its recording-level metadata and decisions intact.
    origin = conn.execute('''
        SELECT r.id FROM track_sources s
        JOIN recordings r ON r.id=json_extract(s.association_history,'$[0][1]')
        WHERE s.video_id=? AND r.id<>? AND r.redirect_recording_id IS NULL
          AND NOT EXISTS (SELECT 1 FROM track_sources other WHERE other.recording_id=r.id)
    ''', (video, recording)).fetchone()
    if origin is not None and not _reference_conflicts(conn, origin[0], reference):
        return origin[0]
    return conn.execute('''
        INSERT INTO recordings(identity_key,title,artist,created_at)
        SELECT ?,COALESCE(orig_title,title),COALESCE(orig_artist,artist),?
        FROM track_sources WHERE video_id=?
    ''', ('@youtube-review:' + uuid4().hex, now, video)).lastrowid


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
        SELECT h.value->>2 FROM track_sources s,json_each(s.association_history) h
        WHERE s.video_id=? AND h.value->>1=? AND h.value->>3=?
          AND json_extract(h.value->>4,'$.review_id')=?
    ''', (video, recording, SOURCE_REVIEW_ORIGIN, review)).fetchone()
    return row[0] if row else None


def genre_work(conn, recording, reference):
    """Reuse one accepted MusicBrainz work without accepting a new relationship.

    A rejected, withdrawn, conflicting or multiple work conclusion must not be
    replaced silently by another provider request. Return its disposition too.
    """
    rows = conn.execute(f'''
        SELECT l.status,l.evidence FROM recording_relationships l
        WHERE l.recording_id=? AND l.kind='performance_of' AND {CURRENT}
    ''', (recording,)).fetchall()
    if not rows:
        return None, False
    accepted = [row for row in rows if row['status'] == 'accepted']
    if any(row['status'] in ('rejected', 'withdrawn') for row in rows) or len(accepted) > 1:
        return None, True
    if not accepted:
        return None, False
    evidence = json.loads(accepted[0]['evidence'])
    if evidence.get('recording_reference') != reference:
        return None, True
    return evidence, False


def _move_reviewed_source(conn, video, previous, recording, review, now, *, associate, undo=False):
    if previous == recording:
        return
    # Move only the exact YouTube source and its evidence. Keep both recordings
    # independently addressable so the listener can undo this review.
    associate(video, recording, source=SOURCE_REVIEW_ORIGIN + '_undo' if undo else SOURCE_REVIEW_ORIGIN,
              evidence={'review_id': review}, now=now, same_recording=False)


def review_musicbrainz_recording(conn, recording, video, action, *, now, reference=None, candidate=None,
                                 expected_review=None, associate):
    """Change a YouTube source's confirmation while retaining its review and source history."""
    reviews = _source_recording_reviews(conn, video)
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
        if candidate is not None:
            offer_musicbrainz_composition(conn, recording, candidate, now)
        return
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
        if candidate is not None:
            offer_musicbrainz_composition(conn, target, candidate, now)


def _insert_source_review(conn, recording, video, reference, disposition, status, now):
    return conn.execute('''
        INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,input_video_id,
                                          status,observed_at,review_disposition)
        VALUES (?,'musicbrainz','recording',?,'user',?,?,?,?)
    ''', (recording, reference, video, status, now, disposition)).lastrowid


def _reviewable_work_evidence(conn, recording, row):
    evidence = json.loads(row['evidence'])
    if row['status'] != 'candidate' or row['source'] != 'musicbrainz':
        return evidence
    while True:
        reference = evidence.get('recording_reference')
        if not reference or _has_recording_reference(conn, recording, reference):
            return evidence
        row = conn.execute('''
            SELECT previous_id,evidence FROM recording_relationships
            WHERE id=? AND status='candidate' AND source='musicbrainz'
        ''', (row['previous_id'],)).fetchone()
        if row is None:
            return None
        evidence = json.loads(row['evidence'])


def _has_recording_reference(conn, recording, reference):
    if any(source['target'] == recording for source in _exact_musicbrainz_sources(conn, 'value', (reference,))):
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
    evidence = json.loads(candidate['evidence'])
    reference = evidence.get('recording_reference')
    work_reference = evidence.get('work_reference')
    if (evidence.get('scheme') != 'musicbrainz' or evidence.get('relation') != PERFORMANCE_RELATION
            or not reference or not work_reference or not _has_recording_reference(conn, recording, reference)
            or _reference_conflicts(conn, recording, reference)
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
              AND json_extract(l.evidence,'$.work_reference')=? AND {CURRENT}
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
    for row in current:
        evidence = json.loads(row['evidence'])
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
            previous_refs = _reference_values(json.loads(current['evidence']))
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
            group = _link_group(conn, other, group, follows_composition=inferred)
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
        group = _link_group(conn, other, None, follows_composition=True)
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
        for group in _groups(conn, recording):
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
        SELECT l.*,p.status AS previous_status,p.evidence AS previous_evidence,({CURRENT}) AS current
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
    for row in rows:
        target = next(field for field in TARGETS if row[field] is not None)
        evidence = json.loads(row['previous_evidence'] or row['evidence'])
        evidence['undo'] = batch
        changed |= _add(conn, row['recording_id'], row['kind'], target, row[target],
                        row['previous_status'] or 'withdrawn', evidence, change, now,
                        matcher_version=row['matcher_version'])
    if changed:
        _changed(conn)
