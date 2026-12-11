"""Current likeness-group facts and bounded membership writes."""
import hashlib
import json
import math
import uuid

from yt_playlist.repos.recording_library import RECORDINGS_SQL as LIBRARY_RECORDINGS_SQL
from yt_playlist.core.sql import chunked, in_placeholders


def available(conn):
    """Check for a current group without loading its definition or members."""
    return conn.execute('SELECT 1 FROM taste_groups WHERE current_definition IS NOT NULL LIMIT 1').fetchone() is not None


def publish_initial(conn, prepared, library, now):
    """Install the first flat partition inside the caller's transaction."""
    from yt_playlist.core.activity import check_stopping

    if available(conn):
        return False
    for description, keys in prepared:
        check_stopping()
        identity = uuid.uuid4().hex
        row = conn.execute('''INSERT INTO taste_groups(external_key,created_at,current_definition)
            VALUES(?,?,?)''', (identity, now, json.dumps(description, separators=(',', ':'),
                                                        ensure_ascii=False)))
        for key in keys:
            if key not in library:
                raise ValueError('Initial group contains a recording outside Library')
            changed = conn.execute('UPDATE group_members SET group_id=? '
                                   'WHERE recording_id=? AND group_id IS NULL',
                                   (row.lastrowid, library[key][0]))
            if changed.rowcount != 1:
                raise ValueError('Initial group membership changed during publication')
    return bool(prepared)


def definitions(conn):
    """Descriptions belong to stable identities; sizes reflect live Library rows."""
    rows = conn.execute(f'''SELECT g.id,g.external_key,g.current_definition,count(l.recording_id)
        FROM taste_groups g
        LEFT JOIN group_members m ON m.group_id=g.id
        LEFT JOIN ({LIBRARY_RECORDINGS_SQL}) l ON l.recording_id=m.recording_id
        WHERE g.current_definition IS NOT NULL
        GROUP BY g.id HAVING count(l.recording_id)>0 ORDER BY g.id''').fetchall()
    return [{**json.loads(raw), 'id': identity, 'group_id': key, 'size': size}
            for identity, key, raw, size in rows]


def group_sizes(conn):
    """Only scoped Library members can contribute to placement size pressure."""
    return dict(conn.execute(f'''SELECT m.group_id,count(*) FROM ({LIBRARY_RECORDINGS_SQL}) l
        JOIN group_members m ON m.recording_id=l.recording_id
        WHERE m.group_id IS NOT NULL GROUP BY m.group_id'''))


def ungrouped_count(conn):
    return conn.execute(f'''SELECT count(*) FROM ({LIBRARY_RECORDINGS_SQL}) l
        LEFT JOIN group_members m ON m.recording_id=l.recording_id
        WHERE m.group_id IS NULL''').fetchone()[0]


def member_keys(conn, keys=None):
    """Map current scoped recording keys to stable external group identities."""
    if keys is None:
        return dict(conn.execute(f'''SELECT l.identity_key,g.external_key
            FROM ({LIBRARY_RECORDINGS_SQL}) l
            JOIN group_members m ON m.recording_id=l.recording_id
            JOIN taste_groups g ON g.id=m.group_id
            WHERE g.current_definition IS NOT NULL'''))
    result = {}
    for batch in chunked(tuple(dict.fromkeys(keys))):
        result.update(conn.execute(f'''SELECT l.identity_key,g.external_key
            FROM ({LIBRARY_RECORDINGS_SQL}) l
            JOIN group_members m ON m.recording_id=l.recording_id
            JOIN taste_groups g ON g.id=m.group_id
            WHERE g.current_definition IS NOT NULL
              AND l.identity_key IN ({in_placeholders(batch)})''', batch))
    return result


def recording_groups(conn):
    """Map current Library recording rows to their one stable serving group."""
    return {recording_id: (group_key,) for recording_id, group_key in conn.execute(f'''
        SELECT m.recording_id,g.external_key
        FROM ({LIBRARY_RECORDINGS_SQL}) l
        JOIN group_members m ON m.recording_id=l.recording_id
        JOIN taste_groups g ON g.id=m.group_id
        WHERE g.current_definition IS NOT NULL''')}


def membership_ids(conn):
    """Map prepared Library keys to current row identities for a grooming sweep."""
    return dict(conn.execute(f'''SELECT l.identity_key,m.group_id
        FROM ({LIBRARY_RECORDINGS_SQL}) l
        JOIN group_members m ON m.recording_id=l.recording_id
        WHERE m.group_id IS NOT NULL'''))


def membership_digest(conn):
    """Invalidate derived listening reports after a move without storing generations."""
    digest = hashlib.sha256()
    for recording_id, group_id in conn.execute(f'''SELECT m.recording_id,m.group_id
        FROM group_members m JOIN ({LIBRARY_RECORDINGS_SQL}) l ON l.recording_id=m.recording_id
        WHERE m.group_id IS NOT NULL ORDER BY m.recording_id'''):
        digest.update(f'{recording_id}:{group_id};'.encode())
    return digest.hexdigest()


def member_states(conn):
    """Read current sweep state once so changed inputs can take the next batch."""
    return {recording_id: (group_id, digest, cursor)
            for recording_id, group_id, digest, cursor in conn.execute(f'''
                SELECT m.recording_id,m.group_id,m.groomed_input_digest,m.exploration_cursor
                FROM ({LIBRARY_RECORDINGS_SQL}) l
                JOIN group_members m ON m.recording_id=l.recording_id''')}


def adjacent_groups(conn, group_id, *, limit=None):
    """Use the same supported group connections as Home and On Air."""
    nearby = [(right if left == group_id else left, likeness, support)
              for left, right, likeness, support in _group_crossings(conn, group_id)]
    nearby.sort(key=lambda row: (-row[1] * row[2], -row[1], -row[2], row[0]))
    return nearby[:limit]


def adjacency_map(conn, *, from_groups=None):
    """Read connections incident to the requested traversal frontier."""
    origins = None if from_groups is None else set(from_groups)
    adjacent = {}
    for left, right, likeness, support in _group_crossings(conn, incident_groups=origins):
        if origins is None or left in origins:
            adjacent.setdefault(left, []).append((right, likeness, support))
        if origins is None or right in origins:
            adjacent.setdefault(right, []).append((left, likeness, support))
    for group in adjacent:
        adjacent[group].sort(key=lambda row: (-row[1] * row[2], -row[1], -row[2], row[0]))
    return adjacent


def _group_crossings(conn, group_id=None, *, group_ids=None, incident_groups=None):
    """A member contributes its best supported link to the other group once.

    Likeness is the support-weighted mean of those links. Support is their
    total evidence divided by both groups' current Library membership, including
    members with no crossing. Their product is the mean supported likeness per
    member: one exceptional pair cannot describe two otherwise unrelated groups.
    Missing evidence lowers route weight without deleting an exploration path.
    """
    from yt_playlist.core.activity import check_stopping

    selected, parameters = '', ()
    if group_ids is not None:
        parameters = tuple(sorted(set(group_ids)))
        if not parameters:
            return []
        selected = ' AND m.group_id IN (' + in_placeholders(parameters) + ')'
    # Inline the membership scope so a selected group reaches the existing
    # group/member and edge endpoint indexes before reading any crossings.
    scoped = f'''WITH library AS NOT MATERIALIZED ({LIBRARY_RECORDINGS_SQL}),
        scoped AS NOT MATERIALIZED (
            SELECT m.recording_id,m.group_id FROM group_members m
            JOIN library l ON l.recording_id=m.recording_id
            WHERE m.group_id IS NOT NULL {selected}
        )'''
    links = '''SELECT a.group_id,b.group_id,e.recording_a_id,e.recording_b_id,
                      e.likeness,e.evidence_support
        FROM scoped a JOIN recording_neighbor_edges e ON e.recording_a_id=a.recording_id
        JOIN scoped b ON b.recording_id=e.recording_b_id
        WHERE a.group_id<>b.group_id AND e.evidence_support>0'''
    if group_id is not None:
        incident_groups = (group_id,)
    if incident_groups is not None:
        origins = tuple(sorted(set(incident_groups)))
        if not origins:
            return []
        slots = in_placeholders(origins)
        # The two endpoint lookups are disjoint: an edge crossing out of this
        # frontier is read once even when both endpoints are in it. An OR would
        # scan the whole graph instead of using the edge endpoint indexes.
        links = (links + f' AND a.group_id IN ({slots}) UNION ALL ' + links +
                 f' AND b.group_id IN ({slots}) AND a.group_id NOT IN ({slots})')
        parameters += origins * 3
    rows = conn.execute(scoped + '\n' + links, parameters).fetchall()
    best = {}
    for index, (a, b, recording_a, recording_b, likeness, support) in enumerate(rows):
        if index % 256 == 0:
            check_stopping()
        pair = (min(a, b), max(a, b))
        members = best.setdefault(pair, {})
        strength = (likeness * support, likeness, support)
        for recording in (recording_a, recording_b):
            if recording not in members or strength > members[recording]:
                members[recording] = strength
    if not best:
        return []
    groups = sorted({identity for pair in best for identity in pair})
    sizes = dict(conn.execute(f'''SELECT m.group_id,count(*) FROM group_members m
        JOIN ({LIBRARY_RECORDINGS_SQL}) l ON l.recording_id=m.recording_id
        WHERE m.group_id IN ({in_placeholders(groups)}) GROUP BY m.group_id''', groups))
    result = []
    for (left, right), members in best.items():
        check_stopping()
        # Endpoint lookup order must not change tied routes between a targeted
        # read and the landscape's broader read.
        weighted = math.fsum(row[0] for row in members.values())
        support = math.fsum(row[2] for row in members.values())
        result.append((left, right, weighted / support, support / (sizes[left] + sizes[right])))
    return result


def group_for_recording(conn, recording_id):
    row = conn.execute('SELECT group_id,groomed_input_digest,exploration_cursor '
                       'FROM group_members WHERE recording_id=?', (recording_id,)).fetchone()
    return tuple(row) if row is not None else None


def ensure_scoped_rows(conn):
    """New Library recordings enter the sweep as ungrouped, including played gaps."""
    conn.execute(f'''INSERT INTO group_members(recording_id)
        SELECT l.recording_id FROM ({LIBRARY_RECORDINGS_SQL}) l
        WHERE NOT EXISTS(SELECT 1 FROM group_members m WHERE m.recording_id=l.recording_id)''')


def require_current_recordings(conn, recording_ids):
    """A completed grouping result must still name real canonical recordings."""
    ids = list(dict.fromkeys(recording_ids))
    if not ids:
        return
    current = set()
    for batch in chunked(ids):
        placeholders = in_placeholders(batch)
        current.update(row[0] for row in conn.execute(
            f'SELECT id FROM recordings WHERE id IN ({placeholders}) AND redirect_recording_id IS NULL',
            batch))
    if len(current) != len(ids):
        raise ValueError('Grouping publication refers to deleted or merged recordings')


def advance(conn, recording_id, expected_group, *, destination, digest, cursor):
    """Commit one checked move and its exploration state in the caller's batch."""
    if digest is not None and (not isinstance(digest, bytes) or len(digest) != 32):
        raise ValueError('Grouping input digest must be 32 bytes')
    if type(cursor) is not int or cursor < 0:
        raise ValueError('Grouping exploration cursor must be nonnegative')
    changed = conn.execute('''UPDATE group_members SET group_id=?,groomed_input_digest=?,
        exploration_cursor=? WHERE recording_id=? AND group_id IS ?''',
        (destination, digest, cursor, recording_id, expected_group))
    return changed.rowcount == 1


def create_group(conn, description, now):
    """Create a stable identity for a supported current cohort."""
    row = conn.execute('''INSERT INTO taste_groups(external_key,created_at,current_definition)
        VALUES(?,?,?)''', (uuid.uuid4().hex, now,
                         json.dumps(description, separators=(',', ':'), ensure_ascii=False)))
    return row.lastrowid


def refresh_definitions(conn, descriptions):
    """Replace only changed descriptions while retaining stable group IDs."""
    for group_id, description in descriptions.items():
        current = conn.execute('SELECT current_definition FROM taste_groups WHERE id=?',
                               (group_id,)).fetchone()
        if current is None or current[0] is None:
            raise ValueError('Current group identity changed during naming')
        encoded = json.dumps(description, separators=(',', ':'), ensure_ascii=False)
        if encoded != current[0]:
            conn.execute('UPDATE taste_groups SET current_definition=? WHERE id=?',
                         (encoded, group_id))


def move_cohort(conn, recording_ids, source_group, destination_group, *, reset_progress=True):
    """Move a checked cohort in the caller's graph publication transaction."""
    for recording_id in recording_ids:
        reset = ',groomed_input_digest=NULL,exploration_cursor=0' if reset_progress else ''
        changed = conn.execute(f'''UPDATE group_members SET group_id=?{reset}
            WHERE recording_id=? AND group_id IS ?''',
            (destination_group, recording_id, source_group))
        if changed.rowcount != 1:
            raise ValueError('Live group cohort changed during grooming publication')
