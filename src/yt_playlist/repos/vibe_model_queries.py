"""Bounded SQL facts and immutable identities for shared vibe models."""
from itertools import batched

from yt_playlist.core.activity import check_stopping
from yt_playlist.core.schema_contract import tokens
from yt_playlist.repos import recording_library
from yt_playlist.repos.schema_inspection import definitions
from yt_playlist.core.sql import chunked, in_placeholders


def album_facts(conn, recordings):
    """Album identity and distinct-owner count in bounded indexed batches."""
    result = {}
    for batch in chunked(recordings, 200):
        check_stopping()
        marks = in_placeholders(batch)
        sql = ('SELECT o.recording_id,t.album_id FROM album_track_occurrences o '
            'JOIN album_tracklists t ON t.id=o.tracklist_id JOIN albums a ON a.current_tracklist_id=t.id '
            'WHERE o.recording_id IN (' + marks + ') '
            'UNION ALL SELECT recording_id,album_id FROM album_item_observations WHERE recording_id IN (' + marks + ') '
            'UNION ALL SELECT e.recording_id,i.album_id FROM track_sources e '
            'JOIN album_item_observations i ON i.entry_id=e.id WHERE e.recording_id IN (' + marks + ')')
        result.update((row[0], (row[1], row[2])) for row in conn.execute(
            'SELECT recording_id,min(album_id),count(DISTINCT album_id) FROM (' + sql + ') GROUP BY recording_id', batch * 3))
    return result


def training_rows(conn, vibe, limit):
    """Return at most limit plus one original rows so callers detect overflow."""
    return [dict(row) for row in conn.execute(
        'SELECT v.recording_id,v.measurement_id,v.artist_key,v.subgenre_key,'
        'm.score,m.support,m.source,m.input_digest '
        'FROM recording_vibes v '
        f'JOIN ({recording_library.ENRICHMENT_SQL}) scope ON scope.recording_id=v.recording_id '
        'JOIN measurements m ON m.id=v.measurement_id '
        "WHERE v.vibe=? AND m.source='audio_measurement' AND v.source='audio_measurement' "
        'AND m.support>0 ORDER BY v.recording_id LIMIT ?', (vibe, limit + 1))]


def linked(conn, prediction):
    row = conn.execute('SELECT model_generation FROM predictions WHERE id=?',
                       (prediction,)).fetchone()
    return row[0].hex() if row and row[0] is not None else None


def subject(conn, prediction):
    return conn.execute('SELECT vibe,recording_id FROM predictions WHERE id=?', (prediction,)).fetchone()


def receipt_marker(conn, prediction):
    row = conn.execute('SELECT provenance_fingerprint,provenance_state,model_generation FROM predictions '
                       'WHERE id=? AND provenance_state IS NOT NULL', (prediction,)).fetchone()
    return (row[0], row[1], row[2].hex() if row[2] is not None else None) if row else None


def receipt_markers(conn, predictions):
    ids = list(dict.fromkeys(predictions))
    result = {pid: None for pid in ids}
    for batch in batched(ids, 400):
        marks = in_placeholders(batch)
        for pid, fingerprint, state, generation in conn.execute(
                f'SELECT id,provenance_fingerprint,provenance_state,model_generation FROM predictions '
                f'WHERE id IN ({marks}) AND provenance_state IS NOT NULL', batch):
            result[pid] = (fingerprint, state, generation.hex() if generation is not None else None)
    return result


def insert_measurements(conn, rows):
    conn.executemany('INSERT INTO measurements '
                     '(id,recording_id,vibe,score,support,source,input_digest,measured_at) '
                     'VALUES (?,?,?,?,?,?,?,?)', rows)


def retain_measurements(conn, identities):
    for batch in batched(dict.fromkeys(identities), 128):
        slots = in_placeholders(batch)
        found = conn.execute(f'SELECT count(*) FROM measurements WHERE id IN ({slots})', batch).fetchone()[0]
        if found != len(batch):
            raise ValueError('Model evidence requires existing original measurements')
        conn.execute(f'UPDATE measurements SET used_by_model=1 WHERE used_by_model=0 AND id IN ({slots})', batch)


def referenced(conn, generation, *, inline_heads=True):
    from yt_playlist.core.vibe_model_files import HEAD_PREFIX

    head = (conn.execute('SELECT 1 FROM vibe_definitions WHERE joint_head=? LIMIT 1', (generation,)).fetchone()
            if inline_heads else conn.execute('SELECT 1 FROM settings WHERE key GLOB ? AND value=? LIMIT 1',
                                               (HEAD_PREFIX + '*', generation)).fetchone())
    return (head
            or conn.execute(
                'SELECT 1 FROM predictions p JOIN recording_vibes rv '
                'ON rv.recording_id=p.recording_id AND rv.vibe=p.vibe AND rv.prediction_id=p.id '
                "WHERE p.model_generation=? AND p.provenance_state='ready' LIMIT 1",
                (bytes.fromhex(generation),)).fetchone())


def measurement_rows(conn, identities):
    if not 0 < len(identities) <= 128:
        raise ValueError('Shared model measurements require a bounded batch')
    return [dict(row) for row in conn.execute(
        'SELECT m.id,m.recording_id,m.vibe,m.score,m.support,m.source,m.input_digest FROM measurements m '
        'WHERE m.id IN (' + in_placeholders(identities) + ')', identities)]


def assert_idle(conn):
    if conn.in_transaction:
        raise RuntimeError('Shared model collection requires committed SQL')


def receipt_facts(conn, prediction, artists):
    row = conn.execute('SELECT vibe,recording_id,model_generation,provenance_fingerprint,provenance_state '
                       'FROM predictions WHERE id=?', (prediction,)).fetchone()
    generation = row[2].hex() if row and row[2] is not None else None
    return {'prediction': tuple(row[:2]) if row else None, 'generation': generation,
            'marker': (row[3], row[4], generation) if row and row[4] is not None else None,
            'artists': {artist for artist in artists if type(artist) is int and conn.execute(
                'SELECT 1 FROM artists WHERE id=?', (artist,)).fetchone()}}


def install_receipts(conn, generations, roots, markers):
    # Explicit rebuild callers already own their SQL batch. Runtime model
    # publication uses the prediction repository's ordered publication.
    if not conn.in_transaction:
        raise RuntimeError('Receipt rebuild requires its SQL batch')
    retain_measurements(conn, roots)
    models = dict(generations)
    conn.executemany("UPDATE predictions SET model_generation=?,provenance_fingerprint=?,"
                     "provenance_bytes=?,provenance_state='ready' WHERE id=? AND provenance_state IS NULL",
                     ((models[pid], fingerprint, size, pid) for pid, fingerprint, size in markers))


def referenced_file(conn, generation, file_reference, file_digest, *, inline_heads=True):
    if type(generation) is int:
        digest = file_digest(generation)
        if digest is None:
            return False
        return file_reference(digest) == generation and bool(referenced(conn, digest, inline_heads=inline_heads))
    if file_reference(generation) is not None:
        return False
    return bool(referenced(conn, generation, inline_heads=inline_heads))


def offline_schema(conn):
    schema = definitions(conn, ('vibe_model_file_writes', 'ix_vibe_model_file_identity', 'vibe_definitions'))
    return ('vibe_model_file_writes' in schema, 'ix_vibe_model_file_identity' in schema,
            'joint_head' in tokens(schema.get('vibe_definitions')))


def legacy_file_reference(conn, generation):
    row = conn.execute("SELECT id FROM vibe_model_file_writes WHERE generation=? AND file_status='ready' "
                       'ORDER BY id DESC LIMIT 1', (bytes.fromhex(generation),)).fetchone()
    return row[0] if row else None


def legacy_file_digest(conn, identity):
    row = conn.execute('SELECT generation FROM vibe_model_file_writes WHERE id=?', (identity,)).fetchone()
    return row[0].hex() if row else None


def available(conn):
    return bool(definitions(conn, ('prediction_model_generations', 'predictions_provenance_immutable')))


def referenced_generations(conn, *, inline_heads):
    from yt_playlist.core.vibe_model_files import HEAD_PREFIX

    seen = set()
    # Expired history no longer requires its model. Its SQL identity lasts
    # until bounded prediction-history retirement removes that calculation.
    if definitions(conn, ('prediction_model_generations',)):
        sql = ("SELECT DISTINCT g.generation FROM prediction_model_generations g "
               "JOIN prediction_provenance p ON p.prediction_id=g.prediction_id "
               "JOIN predictions pred ON pred.id=g.prediction_id "
               "JOIN recording_vibes rv ON rv.recording_id=pred.recording_id AND rv.vibe=pred.vibe AND rv.prediction_id=pred.id "
               "WHERE p.state='ready'")
    else:
        sql = ("SELECT DISTINCT p.model_generation FROM predictions p "
               "JOIN recording_vibes rv ON rv.recording_id=p.recording_id AND rv.vibe=p.vibe AND rv.prediction_id=p.id "
               "WHERE p.model_generation IS NOT NULL AND p.provenance_state='ready'")
    for generation, in conn.execute(sql):
        seen.add(generation.hex())
        yield generation.hex()
    heads = (conn.execute("SELECT joint_head FROM vibe_definitions WHERE joint_head IS NOT NULL")
             if inline_heads else conn.execute("SELECT value FROM settings WHERE key GLOB ?", (HEAD_PREFIX + '*',)))
    for generation, in heads:
        if generation and generation not in seen:
            seen.add(generation)
            yield generation
