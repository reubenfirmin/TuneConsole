"""Retired labels are cleanup work, never part of a score's identity."""
from yt_playlist.repos.schema_inspection import definitions

UNREFERENCED = '''NOT EXISTS (SELECT 1 FROM measurements WHERE model_version_id=label.id) AND
    NOT EXISTS (SELECT 1 FROM predictions WHERE policy_version_id=label.id) AND
    NOT EXISTS (SELECT 1 FROM recording_vibes WHERE inputs_version_id=label.id)'''


def available(conn):
    return 'vibe_versions' in definitions(conn, ('vibe_versions',))


def clear(conn, measurements, predictions):
    if not available(conn):
        return
    conn.executemany('UPDATE measurements SET model_version_id=NULL '
                     'WHERE id=? AND model_version_id IS NOT NULL', ((identity,) for identity in measurements))
    conn.executemany('UPDATE predictions SET policy_version_id=NULL '
                     'WHERE id=? AND policy_version_id IS NOT NULL', ((identity,) for identity in predictions))


def unused(conn, limit):
    if not available(conn):
        return (), ()
    return tuple([row[0] for row in conn.execute(
        f'SELECT id FROM {table} c WHERE {column} IS NOT NULL AND NOT EXISTS '
        f'(SELECT 1 FROM recording_vibes v WHERE v.recording_id=c.recording_id AND v.vibe=c.vibe '
        f'AND v.{reference}=c.id) ORDER BY {column},id LIMIT ?', (limit,))]
        for table, column, reference in (('measurements', 'model_version_id', 'measurement_id'),
                                        ('predictions', 'policy_version_id', 'prediction_id')))


def cleanup_pending(conn):
    return available(conn) and (any(unused(conn, 1)) or conn.execute(
        f'SELECT 1 FROM vibe_versions label WHERE {UNREFERENCED} LIMIT 1').fetchone() is not None)


def retire(conn, measurements, predictions, limit):
    if not available(conn):
        return 0
    changed = 0
    for table, column, reference, identities in (
            ('measurements', 'model_version_id', 'measurement_id', measurements),
            ('predictions', 'policy_version_id', 'prediction_id', predictions)):
        for identity in identities:
            changed += conn.execute(f'UPDATE {table} SET {column}=NULL WHERE id=? AND {column} IS NOT NULL '
                f'AND NOT EXISTS (SELECT 1 FROM recording_vibes v WHERE v.recording_id={table}.recording_id '
                f'AND v.vibe={table}.vibe AND v.{reference}={table}.id)', (identity,)).rowcount
    changed += conn.execute(f'''DELETE FROM vibe_versions WHERE id IN (
        SELECT id FROM vibe_versions label WHERE {UNREFERENCED} ORDER BY id LIMIT ?)''', (limit,)).rowcount
    return changed


def pending(conn, population, limit):
    labels = ('''EXISTS (SELECT 1 FROM recording_vibes v
        LEFT JOIN measurements m ON m.id=v.measurement_id
        LEFT JOIN predictions p ON p.id=v.prediction_id
        WHERE v.recording_id=r.id AND (v.inputs_version_id IS NOT NULL
            OR m.model_version_id IS NOT NULL OR p.policy_version_id IS NOT NULL)) OR '''
        if available(conn) else '')
    return [row[0] for row in conn.execute(f'''SELECT r.identity_key FROM recordings r
        JOIN ({population}) scope ON scope.recording_id=r.id
        WHERE NOT EXISTS (SELECT 1 FROM content_refreshes work WHERE work.identity_key=r.identity_key)
        AND ({labels}EXISTS (SELECT 1 FROM json_each(r.acousticbrainz_estimates) WHERE type='array'))
        ORDER BY r.identity_key LIMIT ?''', (limit,))]
