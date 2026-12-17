"""Current sparse recording adjacency; rejected candidate pairs are never retained."""
from contextlib import closing
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core.sql import chunked, in_placeholders


def neighbors(conn, recording_id, *, limit=32):
    """Both orientations of an unordered pair use indexed endpoint lookups."""
    return [tuple(row) for row in conn.execute('''
        SELECT recording_b_id,likeness,evidence_support
          FROM recording_neighbor_edges WHERE recording_a_id=?
        UNION ALL
        SELECT recording_a_id,likeness,evidence_support
          FROM recording_neighbor_edges WHERE recording_b_id=?
        ORDER BY likeness DESC,evidence_support DESC,recording_b_id LIMIT ?
    ''', (recording_id, recording_id, limit))]


def neighbors_many(conn, recording_ids, *, limit=32):
    """Batch-load incident edges for a cohort of recordings in chunked queries."""
    ids = list(dict.fromkeys(recording_ids))
    result = {rid: [] for rid in ids}
    for batch in chunked(ids):
        marks = in_placeholders(batch)
        for src, other, likeness, support in conn.execute(f'''
            SELECT recording_a_id,recording_b_id,likeness,evidence_support
              FROM recording_neighbor_edges WHERE recording_a_id IN ({marks})
            UNION ALL
            SELECT recording_b_id,recording_a_id,likeness,evidence_support
              FROM recording_neighbor_edges WHERE recording_b_id IN ({marks})
        ''', (*batch, *batch)):
            result[src].append((other, likeness, support))
    for rid, rows in result.items():
        if rows:
            rows.sort(key=lambda row: (-row[1], -row[2], row[0]))
            if len(rows) > limit:
                result[rid] = rows[:limit]
    return result


def adjacent_groups(conn, group_id, *, limit=32):
    """Rank other current groups by their strongest live boundary crossing."""
    from yt_playlist.repos.live_group_queries import adjacent_groups as current_adjacent_groups
    return current_adjacent_groups(conn, group_id, limit=limit)


def update_pairs(conn, *, remove=(), put=()):
    """Apply one groomer's local edge revision in its surrounding transaction.

    The caller decides which links remain traversable. This API never records a
    speculative score merely because the scorer evaluated that pair.
    """
    conn.executemany('DELETE FROM recording_neighbor_edges WHERE recording_a_id=? AND recording_b_id=?', remove)
    conn.executemany('''INSERT INTO recording_neighbor_edges
        (recording_a_id,recording_b_id,likeness,evidence_support,input_digest,scored_at)
        VALUES (?,?,?,?,?,?) ON CONFLICT(recording_a_id,recording_b_id) DO UPDATE SET
        likeness=excluded.likeness,evidence_support=excluded.evidence_support,
        input_digest=excluded.input_digest,scored_at=excluded.scored_at''', put)


def _revise(conn, existing, proposed, protected):
    remove = [pair for pair in existing.keys() - proposed.keys()
              if pair[0] not in protected and pair[1] not in protected]
    put = [row for pair, row in proposed.items()
           if (pair not in existing or (pair[0] not in protected and pair[1] not in protected
                                       and existing[pair] != row[2:5]))]
    update_pairs(conn, remove=remove, put=put)


def replace_current(conn, pairs, *, pending_audio=()):
    """Revise a full sweep without discarding provisional audio-backed links."""
    proposed = {(a, b): (a, b, score, support, digest, at)
                for a, b, score, support, digest, at in pairs}
    existing = {(a, b): (score, support, digest) for a, b, score, support, digest in conn.execute(
        'SELECT recording_a_id,recording_b_id,likeness,evidence_support,input_digest '
        'FROM recording_neighbor_edges')}
    _revise(conn, existing, proposed, set(pending_audio))


def replace_incident(conn, recording_id, pairs, *, pending_audio=()):
    """Revise one bounded neighborhood in the groomer's transaction.

    A pending endpoint may gain supported links from other evidence, but its
    existing links keep their last scores until replacement audio settles.
    """
    proposed = {}
    for a, b, score, support, digest, at in pairs:
        if a >= b or recording_id not in (a, b):
            raise ValueError('Local graph revision contains a non-incident pair')
        proposed[a, b] = (a, b, score, support, digest, at)
    existing = {(a, b): (score, support, digest) for a, b, score, support, digest in conn.execute('''
        SELECT recording_a_id,recording_b_id,likeness,evidence_support,input_digest
        FROM recording_neighbor_edges WHERE recording_a_id=?
        UNION ALL
        SELECT recording_a_id,recording_b_id,likeness,evidence_support,input_digest
        FROM recording_neighbor_edges WHERE recording_b_id=?
    ''', (recording_id, recording_id))}
    _revise(conn, existing, proposed, set(pending_audio))


def pending_audio_remeasurement(conn):
    """Protect direct fits while changed recording inputs await preparation."""
    return {recording_id for recording_id, in conn.execute('''
        SELECT DISTINCT r.id FROM recordings r
        JOIN recording_vibes fit ON fit.recording_id=r.id
        WHERE fit.source='audio_measurement'
          AND EXISTS (SELECT 1 FROM sample_attributes s
                      WHERE s.recording_id=r.id AND s.file_status='ready')
          AND EXISTS (SELECT 1 FROM content_refresh_queue q WHERE q.identity_key=r.identity_key)
    ''')}


def install_replay_storage(conn):
    """Use the shipped table and its reverse index for standalone graph replays."""
    from yt_playlist.core.destination_schema import statements

    for sql in statements():
        if sql.startswith(('CREATE TABLE recording_neighbor_edges (',
                           'CREATE INDEX ix_recording_neighbor_b ')):
            conn.execute(sql)


def measured_storage_bytes(pairs):
    """Measure target SQLite table and index pages for a replay's actual pairs."""

    with closing(sqlite3.connect(':memory:')) as conn:
        install_replay_storage(conn)
        update_pairs(conn, put=((left, right, score, support, bytes(32), 0.)
                                for left, right, score, support in pairs))
        conn.commit()
        pages = conn.execute('PRAGMA page_count').fetchone()[0]
        page_bytes = conn.execute('PRAGMA page_size').fetchone()[0]
        return pages * page_bytes
