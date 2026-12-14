"""Resolve version groups, membership and exclusions across recording redirects."""
from collections import defaultdict
from uuid import uuid4

from yt_playlist.core.sql import chunked, in_placeholders
from yt_playlist.repos.state_document_files import REDIRECTS
from yt_playlist.util.version_policy import VersionSelection


RELATIONSHIP_REVISION = 'relationship_revision'
RECORDING_KINDS = ('live_of', 'remix_of', 'edit_of', 'alternate_take_of', 'cover_of', 'samples', 'references')
WHOLE_RECORDING_KINDS = RECORDING_KINDS[:5]
CURRENT = 'NOT EXISTS (SELECT 1 FROM recording_relationships n WHERE n.previous_id=l.id)'
CURRENT_IDS = f'SELECT l.id FROM recording_relationships l WHERE {CURRENT}'
ACCEPTED_GROUP = f"l.kind='version_group' AND l.status='accepted' AND {CURRENT}"


def member_tracks(conn, keys):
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


def target_recordings_cte(count=1):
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


def revision(conn):
    if not REDIRECTS.available(conn):
        return '0'
    value = REDIRECTS.read(conn, RELATIONSHIP_REVISION)
    return '0' if value is None else str(value)


def policy(conn, *, destination=()):
    return {'confirmed_memberships': group_memberships(conn)[0], 'destination_recordings': list(destination),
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
            cte = target_recordings_cte(len(batch))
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


def group_memberships(conn, *, only_groups=None):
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
                cte = target_recordings_cte(len(batch))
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
            cte = target_recordings_cte(len(batch))
            link_rows.extend(conn.execute(f'''
                WITH {cte}
                SELECT DISTINCT a.identity_key,b.identity_key,
                       COALESCE(l.inference_group,g.version_group_id)
                FROM target_recordings tr
                CROSS JOIN recording_relationships l ON l.recording_id=tr.id
                JOIN recordings source ON source.id=l.recording_id
                JOIN recordings target ON target.id=l.related_recording_id
                JOIN recordings a ON a.id=COALESCE(source.redirect_recording_id,source.id)
                JOIN recordings b ON b.id=COALESCE(target.redirect_recording_id,target.id)
                LEFT JOIN recording_relationships g ON g.change_id=l.change_id AND g.kind='version_group'
                  AND g.status='accepted' AND l.inference_group_recorded=0
                WHERE l.kind IN ({kinds}) AND l.status='accepted' AND {CURRENT}
            ''', [*batch, *batch, *WHOLE_RECORDING_KINDS]))
    else:
        link_rows = conn.execute(f'''
            WITH heads AS MATERIALIZED ({CURRENT_IDS})
            SELECT DISTINCT a.identity_key,b.identity_key,
                   COALESCE(l.inference_group,g.version_group_id)
            FROM heads CROSS JOIN recording_relationships l ON l.id=heads.id
            JOIN recordings source ON source.id=l.recording_id
            JOIN recordings target ON target.id=l.related_recording_id
            JOIN recordings a ON a.id=COALESCE(source.redirect_recording_id,source.id)
            JOIN recordings b ON b.id=COALESCE(target.redirect_recording_id,target.id)
            LEFT JOIN recording_relationships g ON g.change_id=l.change_id AND g.kind='version_group'
              AND g.status='accepted' AND l.inference_group_recorded=0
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


def groups_for_recording(conn, recording):
    return [row[0] for row in conn.execute(f'''
        WITH {target_recordings_cte()}
        SELECT DISTINCT l.version_group_id FROM target_recordings tr
        CROSS JOIN recording_relationships l ON l.recording_id=tr.id
        WHERE {ACCEPTED_GROUP}
        ORDER BY l.version_group_id
    ''', (recording, recording))]


def link_group(conn, recording, group, *, follows_composition):
    groups = groups_for_recording(conn, recording)
    if group is not None:
        if group not in groups:
            raise ValueError('Choose an existing group for the other recording.')
        return group

    aliases = group_memberships(conn)[1] if len(groups) > 1 else {}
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
