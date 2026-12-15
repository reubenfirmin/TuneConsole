"""Lineage and capture queries for offline Vibe audits."""

from yt_playlist.repos.schema_catalog import catalog_rows
from yt_playlist.core.sql import in_placeholders


def contributor_measurements(conn, inputs, limit):
    marks = in_placeholders(inputs)
    return [dict(row) for row in conn.execute(f'''
        SELECT m.id,m.recording_id,m.source,m.input_digest FROM measurements m
        WHERE m.id IN ({marks}) ORDER BY m.recording_id,m.id LIMIT ?''', (*inputs, limit))]


def profiled_recordings(conn):
    return conn.execute('''SELECT id,identity_key,title,artist FROM recordings
        WHERE musical_profile_version IS NOT NULL ORDER BY id''')


def recording_profile_sources(conn, recording_id):
    return conn.execute('''SELECT p.id AS source_id,p.id AS source_key,p.musical_profile_digest AS digest
        FROM rec_musical_links l JOIN rec_musical_sources p ON p.id=l.source_id
        WHERE l.recording_id=? ORDER BY p.provider,p.scope,p.entity_id''', (recording_id,))


def current_fit_lineage(conn, key):
    return [dict(row) for row in conn.execute('''
        SELECT v.*,m.input_digest,p.lineage_complete
        FROM recording_vibes v JOIN recordings r ON r.id=v.recording_id
        LEFT JOIN measurements m ON m.id=v.measurement_id
        LEFT JOIN predictions p ON p.id=v.prediction_id WHERE r.identity_key=? ORDER BY v.vibe''', (key,))]


def measurement_samples(conn, measurement_id):
    return [row[0] for row in conn.execute(
        'SELECT sample_id FROM measurement_samples WHERE measurement_id=? ORDER BY sample_id', (measurement_id,))]


def measurement_sample_count(conn, measurement_id):
    return conn.execute('SELECT COUNT(*) FROM measurement_samples WHERE measurement_id=?',
                        (measurement_id,)).fetchone()[0]


def lineage_counts(conn):
    from .research_metadata import schema_tables, table_row_count

    tables = set(schema_tables(conn))
    return {name: table_row_count(conn, name)
            for name in ('recording_vibes', 'measurements', 'measurement_samples', 'predictions',
                         'play_events', 'play_event_sources', 'listening_observations') if name in tables}


def predictions_with_lineage(conn):
    return conn.execute('''
        SELECT p.id AS prediction_id,p.recording_id,p.vibe,p.kind,p.lineage_complete
        FROM predictions p WHERE p.provenance_state='ready' ORDER BY p.id DESC''')


def recording_provider_sources(conn, recording_id):
    return [dict(row) for row in conn.execute('''
        SELECT s.id AS source_id,s.id AS source_key,s.provider,s.scope,s.entity_id FROM rec_musical_links l
        JOIN rec_musical_sources s ON s.id=l.source_id
        WHERE l.recording_id=? ORDER BY s.provider,s.scope,s.entity_id LIMIT 64
    ''', (recording_id,)) if row['scope'] == 'recording']


def recording_provider_choices(conn, recording_id):
    from yt_playlist.repos import metadata_runtime
    from yt_playlist.repos import runtime_metadata_choices

    objects = {row[0] for row in catalog_rows(conn, (
        'catalog_entries', 'metadata_runtime_genres', 'metadata_runtime_choices', runtime_metadata_choices.VIEW))}
    relation = runtime_metadata_choices.VIEW if runtime_metadata_choices.VIEW in objects else 'metadata_runtime_choices'
    owner = 'catalog_entries' if 'catalog_entries' in objects else 'track_sources'
    if 'metadata_runtime_genres' in objects:
        value_sql = (
            'CASE c.kind WHEN 4 THEN c.number_value WHEN 5 THEN ('
            'SELECT g.name FROM metadata_runtime_genres m JOIN genre_catalog g ON g.key=COALESCE('
            '(SELECT genre_key FROM genre_redirects WHERE retired_key=m.genre_key),m.genre_key) '
            'WHERE m.id=c.genre_id) ELSE c.text_value END'
        )
    else:
        value_sql = metadata_runtime.value_expression('c')
    return conn.execute('SELECT ' + metadata_runtime.field_expression('c') + f',json_quote({value_sql}) '
        f'FROM {relation} c JOIN {owner} e ON e.id=c.entry_id WHERE e.recording_id=? AND c.kind<>0 AND c.field<>3',
        (recording_id,))


def direct_measurement_samples(conn, recording_id):
    return conn.execute('''
        SELECT DISTINCT s.* FROM recording_vibes v
        JOIN measurement_samples m USING(measurement_id)
        JOIN sample_attributes s ON s.id=m.sample_id
        WHERE v.recording_id=? AND v.source='audio_measurement'
          AND s.recording_id=v.recording_id AND s.file_status='ready'
        ORDER BY s.point
    ''', (recording_id,)).fetchall()


def measured_mapping_population(conn):
    return conn.execute('''
        SELECT r.id,r.mb_recording_id,
            EXISTS(SELECT 1 FROM recording_identifiers i WHERE i.recording_id=r.id
                AND i.scheme='musicbrainz' AND i.entity_type='recording' AND i.source='musicbrainz'
                AND i.status<>'conflicting' AND lower(i.value)=lower(r.mb_recording_id)) AS corroborated
        FROM recordings r JOIN recording_vibes v ON v.recording_id=r.id
        WHERE v.source='audio_measurement' GROUP BY r.id ORDER BY r.id
    ''').fetchall()


def linked_acousticbrainz_ids(conn, recording_id):
    return {row[0] for row in conn.execute('''
        SELECT lower(s.entity_id) FROM rec_musical_links l JOIN rec_musical_sources s ON s.id=l.source_id
        WHERE l.recording_id=? AND s.provider='acousticbrainz' AND s.scope='recording'
    ''', (recording_id,))}


def mapping_artist_ids(conn, recording_id):
    owner = 'catalog_entries' if catalog_rows(conn, ('catalog_entries',)) else 'track_sources'
    return {row[0] for row in conn.execute(f'''
        SELECT a.artist_id FROM entry_artists a JOIN {owner} e ON e.id=a.entry_id
        WHERE e.recording_id=?
    ''', (recording_id,))}
