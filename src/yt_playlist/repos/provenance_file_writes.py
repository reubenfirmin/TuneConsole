"""SQL reservations for immutable, bounded prediction provenance packs."""
from yt_playlist.repos import collection_file_writes
from yt_playlist.repos.sql import in_placeholders


def next_id(conn):
    # Track changes to predictions in the snapshot as well as the sequence.
    return conn.execute("SELECT max(coalesce((SELECT max(id) FROM predictions),0),"
                        "coalesce((SELECT seq FROM sqlite_sequence WHERE name='predictions'),0))+1").fetchone()[0]


def available(conn):
    return conn.execute("SELECT 1 FROM main.sqlite_schema "
                        "WHERE name IN ('prediction_provenance','predictions_provenance_immutable')").fetchone() is not None


def file_reference(conn, file_id):
    return conn.execute("SELECT content_digest,byte_size,file_status FROM collection_file_writes "
                       "WHERE kind='prediction-provenance' AND file_address=?",
                       (file_id,)).fetchone()


def provenance_head(conn, prediction_id, *, legacy):
    if legacy:
        return conn.execute('SELECT f.input_fingerprint,f.byte_size,f.state,f.file_id,g.generation '
                           'FROM prediction_provenance f LEFT JOIN prediction_model_generations g USING(prediction_id) '
                           'WHERE f.prediction_id=?', (prediction_id,)).fetchone()
    else:
        return conn.execute('SELECT provenance_fingerprint,provenance_bytes,provenance_state,provenance_file_id,'
                           'model_generation FROM predictions WHERE id=?', (prediction_id,)).fetchone()


def ready_marker(conn, prediction_id):
    return conn.execute('SELECT provenance_fingerprint,provenance_state FROM predictions WHERE id=? '
                       'AND provenance_state IS NOT NULL', (prediction_id,)).fetchone()


def retained_measurements(conn, batch):
    qs = in_placeholders(batch)
    return {row[0] for row in conn.execute(
        f'SELECT id FROM measurements WHERE used_by_model=1 AND id IN ({qs})', batch)}


def prediction(conn, pid):
    return conn.execute('SELECT vibe,recording_id,lineage_complete,kind FROM predictions WHERE id=?', (pid,)).fetchone()


def measurement(conn, mid):
    return conn.execute('SELECT vibe,recording_id FROM measurements WHERE id=?', (mid,)).fetchone()


def artist_exists(conn, aid):
    return conn.execute('SELECT 1 FROM artists WHERE id=?', (aid,)).fetchone() is not None


def has_marker(conn, prediction_id, *, legacy):
    markers = ('SELECT prediction_id FROM prediction_provenance WHERE prediction_id=?' if legacy else
               'SELECT id FROM predictions WHERE id=? AND provenance_state IS NOT NULL')
    return conn.execute(markers, (prediction_id,)).fetchone() is not None


def publish_markers(conn, markers_to_write, *, legacy):
    if legacy:
        conn.executemany("INSERT INTO prediction_provenance(input_fingerprint,byte_size,prediction_id,state) "
                         "VALUES (?,?,?,'ready') ON CONFLICT(prediction_id) DO NOTHING", markers_to_write)
    else:
        conn.executemany("UPDATE predictions SET provenance_fingerprint=?,provenance_bytes=?,"
                         "provenance_state='ready' WHERE id=? AND provenance_state IS NULL", markers_to_write)


def has_sql_links(conn):
    return bool(conn.execute('SELECT 1 FROM prediction_inputs LIMIT 1').fetchone()
                or conn.execute('SELECT 1 FROM prediction_artists LIMIT 1').fetchone())


def installed_links(conn, limit):
    rows = conn.execute('SELECT prediction_id FROM prediction_inputs UNION '
                        'SELECT prediction_id FROM prediction_artists ORDER BY 1 LIMIT ?', (limit,)).fetchall()
    values = []
    for pid, in rows:
        inputs = [row[0] for row in conn.execute('SELECT measurement_id FROM prediction_inputs '
                                                'WHERE prediction_id=? ORDER BY measurement_id', (pid,))]
        artists = [row[0] for row in conn.execute('SELECT artist_id FROM prediction_artists '
                                                 'WHERE prediction_id=? ORDER BY artist_id', (pid,))]
        values.append((pid, inputs, artists))
    return values


def remove_installed_links(conn, pid):
    conn.execute('DELETE FROM prediction_inputs WHERE prediction_id=?', (pid,))
    conn.execute('DELETE FROM prediction_artists WHERE prediction_id=?', (pid,))


def references(conn):
    if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='prediction_provenance'").fetchone():
        columns = conn.execute('PRAGMA main.table_xinfo(prediction_provenance)')
        column = 'file_id' if any(row[1] == 'file_id' for row in columns) else 'NULL'
        sql = 'SELECT DISTINCT prediction_id/128,' + column + " FROM prediction_provenance WHERE state='ready'"
    else:
        sql = "SELECT DISTINCT id/128,provenance_file_id FROM predictions WHERE provenance_state='ready'"
    return conn.execute(sql)


def maintain(conn, now, limit=128):
    """Expire only superseded calculations, thirty days from their saved mtime."""
    rows = conn.execute("SELECT p.id FROM predictions p "
        "WHERE p.provenance_state='ready' AND p.predicted_at<? AND NOT EXISTS(SELECT 1 FROM recording_vibes r "
        "WHERE r.recording_id=p.recording_id AND r.vibe=p.vibe AND r.prediction_id=p.id) "
        "ORDER BY p.predicted_at,p.id LIMIT ?", (now-30*86400, limit)).fetchall()
    for pid, in rows:
        conn.execute("UPDATE predictions SET provenance_state='expired' WHERE id=?", (pid,))
    return len(rows)



def reserve(conn, records):
    return [collection_file_writes.reserve(conn, 'prediction-provenance', '', (record['digest'].hex(), record['size']))
            for record in records]


def complete(conn, records):
    for record in records:
        changed = conn.execute("UPDATE collection_file_writes SET file_status='ready' "
            "WHERE kind='prediction-provenance' AND file_address=? "
            "AND content_digest=? AND byte_size=? AND file_status='pending'",
            (record['file_id'], record['digest'].hex(), record['size'])).rowcount
        if changed != 1:
            raise ValueError('Prediction provenance file reservation changed before completion')
