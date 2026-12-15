"""Bounded SQL facts and immutable identities for shared vibe models."""
from itertools import batched
import math
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core.activity import WorkBudgetExceeded, check_stopping
from yt_playlist.core.schema_contract import tokens
from yt_playlist.repos import recording_library
from yt_playlist.repos.schema_inspection import definitions
from yt_playlist.core.sql import chunked, in_placeholders


def accuracy_changed(conn):
    """Mark completed comparison inputs in their owner's transaction."""
    if not conn.in_transaction:
        raise RuntimeError('Vibe accuracy publication requires an outer transaction')
    conn.execute('UPDATE rec_vibe_pending SET accuracy_revision=accuracy_revision+1 WHERE position=0')


def evidence_changed(conn):
    """Invalidate cached artist evidence after a complete repository write."""
    if not conn.in_transaction:
        raise RuntimeError('Vibe evidence publication requires an outer transaction')
    conn.execute('UPDATE rec_vibe_pending SET evidence_revision=evidence_revision+1 WHERE position=0')


def recording_artists(conn, recordings, *, projected=False):
    """Read complete distinct recording memberships, including an empty set."""
    result = {rid: set() for rid in recordings}
    for batch in chunked(result):
        marks = in_placeholders(batch)
        if projected:
            sql = (f'SELECT id,primary_credit_artist_id FROM recordings WHERE id IN ({marks}) '
                   'UNION ALL SELECT recording_id,artist_id FROM recording_additional_artists '
                   f'WHERE recording_id IN ({marks})')
            parameters = batch * 2
        else:
            sql = ('SELECT DISTINCT e.recording_id,c.artist_id FROM track_sources e '
                   f'JOIN entry_artists c ON c.entry_id=e.id WHERE e.recording_id IN ({marks})')
            parameters = batch
        for rid, artist in conn.execute(sql, parameters):
            if artist is not None:
                result[rid].add(artist)
    return {rid: sorted(artists) for rid, artists in result.items()}


def artist_refreshes(conn, artists, vibes):
    """Queue current artist dependencies within the caller's transaction."""
    if not conn.in_transaction:
        raise RuntimeError('Vibe artist refresh requires an outer transaction')
    conn.executemany('INSERT INTO rec_vibe_pending(group_key) VALUES (?) '
        "ON CONFLICT(group_key) DO UPDATE SET revision=revision+1,cursor=''",
        ((f'@joint-artist:{vibe}:{artist}',) for vibe in sorted(set(vibes)) for artist in sorted(set(artists))))


def credit_changes(conn, before, after):
    """Publish changed donor memberships without keeping another credit copy."""
    changed = False
    for rid, previous in before.items():
        current = after[rid]
        if previous == current:
            continue
        vibes = [row[0] for row in conn.execute(
            "SELECT vibe FROM recording_vibes WHERE recording_id=? AND source='audio_measurement'", (rid,))]
        if vibes:
            artist_refreshes(conn, set(previous) | set(current), vibes)
            changed = True
    if changed:
        evidence_changed(conn)


def selected_evidence_changes(conn, deleted, publications):
    """Compare measured inputs before and after a bounded score publication."""
    keys = list(dict.fromkeys([*(tuple(key) for key in deleted), *((row[0], row[1]) for row in publications)]))
    before = {}
    for batch in chunked(keys, 200):
        wanted = ','.join('(?,?)' for _ in batch)
        before.update(((row[0], row[1]), tuple(row[2:])) for row in conn.execute(
            'WITH wanted(recording_id,vibe) AS (VALUES ' + wanted + ') '
            'SELECT v.recording_id,v.vibe,v.measurement_id,v.subgenre_key '
            'FROM wanted w JOIN recording_vibes v USING(recording_id,vibe)',
            [value for key in batch for value in key]))
    after = dict(before)
    for key in deleted:
        after.pop(tuple(key), None)
    for row in publications:
        after[(row[0], row[1])] = (row[5], row[7])
    changed = [key for key in keys if before.get(key) != after.get(key)
               and any(value is not None and value[0] is not None
                       for value in (before.get(key), after.get(key)))]
    memberships = recording_artists(conn, {rid for rid, _ in changed})
    for rid, vibe in changed:
        artist_refreshes(conn, memberships[rid], (vibe,))
    return bool(changed)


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


def training_rows(conn, vibes, limit, artists):
    """Read selected measurements in recording order, with a separate limit per Vibe."""
    groups = {vibe: [] for vibe in vibes}
    selected = set()
    for batch in chunked(sorted(artists)):
        rows = conn.execute(
            'WITH candidates AS MATERIALIZED ('
            'SELECT DISTINCT e.recording_id FROM entry_artists c INDEXED BY ix_entry_artist_subject '
            'JOIN track_sources e ON e.id=c.entry_id '
            f'WHERE c.artist_id IN ({in_placeholders(batch)})) '
            'SELECT v.vibe,v.recording_id,v.measurement_id,v.subgenre_key,'
            'm.score,m.support,m.source,m.input_digest '
            'FROM candidates c JOIN recording_vibes v ON v.recording_id=c.recording_id '
            f'JOIN ({recording_library.ENRICHMENT_SQL}) scope ON scope.recording_id=v.recording_id '
            'JOIN measurements m ON m.id=v.measurement_id '
            f'WHERE v.vibe IN ({in_placeholders(groups)}) '
            "AND m.source='audio_measurement' AND v.source='audio_measurement' AND m.support>0 "
            'AND (SELECT count(DISTINCT credit.artist_id) FROM track_sources source '
            'JOIN entry_artists credit ON credit.entry_id=source.id WHERE source.recording_id=v.recording_id) '
            'BETWEEN 1 AND 16 LIMIT ?',
            (*batch, *groups, len(groups) * limit + 1)).fetchall()
        memberships = recording_artists(conn, {row['recording_id'] for row in rows})
        for source in rows:
            row = dict(source)
            key = row['vibe'], row['recording_id']
            if key in selected:
                continue
            selected.add(key)
            row['artists'] = memberships[row['recording_id']]
            group = groups[row['vibe']]
            if len(group) >= limit:
                raise WorkBudgetExceeded('Joint vibe original manifest exceeds bounded admission')
            group.append(row)
    for group in groups.values():
        group.sort(key=lambda row: row['recording_id'])
    return groups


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


def link_samples(conn, rows):
    rows = tuple(dict.fromkeys(rows))
    for batch in chunked(rows, 200):
        values = ','.join('(?,?)' for _ in batch)
        found = conn.execute('WITH links(measurement_id,sample_id) AS (VALUES ' + values + ') '
                             'SELECT count(*) FROM links l JOIN measurements m ON m.id=l.measurement_id '
                             'JOIN sample_attributes s ON s.id=l.sample_id AND s.recording_id=m.recording_id',
                             [value for row in batch for value in row]).fetchone()[0]
        if found != len(batch):
            raise sqlite3.IntegrityError('Measurement sample belongs to another recording')
    conn.executemany('INSERT OR IGNORE INTO measurement_samples VALUES (?,?)', rows)


def retain_measurements(conn, identities):
    for batch in batched(dict.fromkeys(identities), 128):
        slots = in_placeholders(batch)
        found = conn.execute(f'SELECT count(*) FROM measurements WHERE id IN ({slots})', batch).fetchone()[0]
        if found != len(batch):
            raise ValueError('Model evidence requires existing original measurements')
        conn.execute(f'UPDATE measurements SET used_by_model=1 WHERE used_by_model=0 AND id IN ({slots})', batch)


def referenced(conn, generation):
    head = conn.execute('SELECT 1 FROM vibe_definitions WHERE joint_head=? LIMIT 1', (generation,)).fetchone()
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
    markers = list(markers)
    changed = False
    for batch in chunked([marker[0] for marker in markers]):
        changed |= any(generation != models.get(pid) for pid, generation in conn.execute(
            'SELECT id,model_generation FROM predictions WHERE provenance_state IS NULL AND id IN ('
            + in_placeholders(batch) + ')', batch))
    conn.executemany("UPDATE predictions SET model_generation=?,provenance_fingerprint=?,"
                     "provenance_bytes=?,provenance_file_id=?,provenance_state='ready' WHERE id=? AND provenance_state IS NULL",
                     ((models.get(pid), fingerprint, size, identity, pid) for pid, fingerprint, size, identity in markers))
    if changed:
        accuracy_changed(conn)


def referenced_file(conn, identity, file_reference, file_digest):
    digest = file_digest(identity)
    return digest is not None and file_reference(digest) == identity and bool(referenced(conn, digest))


def available(conn):
    objects = definitions(conn, ('prediction_model_generations', 'predictions'))
    return ('prediction_model_generations' in objects
            or 'provenance_fingerprint' in tokens(objects.get('predictions', '')))


def referenced_generations(conn):
    seen = set()
    # Expired history no longer requires its model. Its SQL identity lasts
    # until bounded prediction-history retirement removes that calculation.
    sql = ("SELECT DISTINCT p.model_generation FROM predictions p "
           "JOIN recording_vibes rv ON rv.recording_id=p.recording_id AND rv.vibe=p.vibe AND rv.prediction_id=p.id "
           "WHERE p.model_generation IS NOT NULL AND p.provenance_state='ready'")
    for generation, in conn.execute(sql):
        seen.add(generation.hex())
        yield generation.hex()
    heads = conn.execute("SELECT joint_head FROM vibe_definitions WHERE joint_head IS NOT NULL")
    for generation, in heads:
        if generation and generation not in seen:
            seen.add(generation)
            yield generation


def prune_unused_measurements(conn, now, *, retain_seconds=7 * 86400, limit=512):
    """Prune superseded or ineligible measurements and their samples; preserve active fits & model inputs."""
    if not conn.in_transaction or not math.isfinite(now):
        raise RuntimeError('Measurement pruning requires an outer transaction and finite time')
    rows = conn.execute(
        'SELECT m.id FROM measurements m '
        'WHERE m.used_by_model=0 '
        '  AND NOT EXISTS ('
        '      SELECT 1 FROM recording_vibes rv '
        '      WHERE rv.recording_id=m.recording_id AND rv.vibe=m.vibe AND rv.measurement_id=m.id'
        '  ) '
        '  AND ('
        "      m.source='provider_measurement' "
        '      OR (m.measured_at IS NOT NULL AND m.measured_at<?) '
        '      OR EXISTS (SELECT 1 FROM recording_vibes rv2 WHERE rv2.recording_id=m.recording_id AND rv2.vibe=m.vibe)'
        '  ) '
        'ORDER BY m.id LIMIT ?',
        (now - retain_seconds, limit),
    ).fetchall()
    removed_measurements = 0
    removed_samples = 0
    if rows:
        ids = [row[0] for row in rows]
        for batch in chunked(ids):
            marks = in_placeholders(batch)
            removed_samples += conn.execute(
                f'DELETE FROM measurement_samples WHERE measurement_id IN ({marks})', batch
            ).rowcount
            removed_measurements += conn.execute(
                f'DELETE FROM measurements WHERE id IN ({marks})', batch
            ).rowcount
    return removed_measurements, removed_samples
