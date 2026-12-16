"""Audit and import reviewed song-version relationships."""
from contextlib import closing
from yt_playlist.core import sqlite as sqlite3

from . import recording_relationships as relationships, recording_versions
from .catalog_query import LIBRARY_RECORDINGS_SQL


SOURCE_FIELDS = ('video_id', 'identity_key', 'title', 'artist', 'album', 'duration_s')


def _sources(conn):
    return {row['video_id']: dict(row) for row in conn.execute('''
        SELECT t.video_id,r.identity_key,t.title,t.artist,t.album,t.duration_s
        FROM catalog_tracks t JOIN recordings r ON r.id=t.recording_id
        WHERE t.video_id IS NOT NULL AND r.redirect_recording_id IS NULL
    ''')}


def audit(path):
    """Read title-derived candidates from a single read-only database snapshot."""
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        return list(_candidates(conn))


def _candidates(conn):
    catalog = _sources(conn)
    memberships = recording_versions.policy(conn)['confirmed_memberships']
    rows = conn.execute(f'''
        WITH library AS MATERIALIZED ({LIBRARY_RECORDINGS_SQL})
        SELECT DISTINCT a.video_id AS base,b.video_id AS version
        FROM catalog_tracks b
        JOIN catalog_tracks a ON a.title=TRIM(SUBSTR(b.title,1,INSTR(b.title,' (')-1)) COLLATE NOCASE
          AND a.artist=b.artist COLLATE NOCASE AND a.recording_id<>b.recording_id
        LEFT JOIN library l1 ON l1.recording_id=a.recording_id
        LEFT JOIN library l2 ON l2.recording_id=b.recording_id
        WHERE a.video_id IS NOT NULL AND b.video_id IS NOT NULL
          AND (l1.recording_id IS NOT NULL OR l2.recording_id IS NOT NULL)
          AND (LOWER(b.title) GLOB '*[ (]remix)*' OR LOWER(b.title) GLOB '*[ (]mix)*'
               OR LOWER(b.title) GLOB '*[ (]edit)*')
        ORDER BY a.title COLLATE NOCASE,a.video_id,b.video_id
    ''')
    for row in rows:
        base, version = catalog.get(row['base']), catalog.get(row['version'])
        if base is None or version is None:
            continue
        same_group = set(memberships.get(base['identity_key'], ())).intersection(
            memberships.get(version['identity_key'], ()))
        if not same_group:
            yield {'base': base, 'version': version}


def _current_decisions(conn, recording):
    rows = conn.execute(f'''
        SELECT l.kind,l.status,l.version_group_id
        FROM recording_relationships l
        JOIN recordings r ON r.id=l.recording_id
        LEFT JOIN recordings other ON other.id=l.related_recording_id
        WHERE (COALESCE(r.redirect_recording_id,r.id)=?
               OR COALESCE(other.redirect_recording_id,other.id)=?)
          AND {relationships.CURRENT}
    ''', (recording, recording))
    groups, protected = set(), False
    for kind, status, group in rows:
        if kind == 'version_group' and status == 'accepted':
            groups.add(group)
        elif (kind in ('version_group', 'performance_of', *relationships.WHOLE_RECORDING_KINDS)
              and status in ('withdrawn', 'rejected')) or (kind == 'component_of' and status == 'accepted'):
            protected = True
    return groups, protected


def apply(conn, links, *, now):
    """Apply reviewed evidence in the caller's write transaction."""
    catalog = _sources(conn)
    result = []
    for link in links:
        base, version = link['base'], link['version']
        original, alternate = base['video_id'], version['video_id']
        status = 'source changed'
        if base == catalog.get(original) and version == catalog.get(alternate):
            status = _apply_link(conn, base, version, link, now)
        result.append({'base': original, 'version': alternate, 'kind': link['kind'], 'status': status})
    return result


def _apply_link(conn, base, version, link, now):
    if base['identity_key'] == version['identity_key']:
        return 'same recording'
    original = relationships.recording_for_video(conn, base['video_id'])
    alternate = relationships.recording_for_video(conn, version['video_id'])
    base_groups, base_protected = _current_decisions(conn, original)
    version_groups, version_protected = _current_decisions(conn, alternate)
    if base_groups.intersection(version_groups):
        return 'already grouped'
    if base_protected or version_protected or version_groups or len(base_groups) > 1:
        return 'existing decision needs review'
    relationships.link(conn, alternate, now=now, kind=link['kind'], other=original,
                       reason=link['evidence'].strip())
    return 'linked'
