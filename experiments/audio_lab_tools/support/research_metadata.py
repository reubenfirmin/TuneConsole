"""Queries for offline metadata inventory and provider comparisons."""


def _identifier(name):
    return '"' + name.replace('"', '""') + '"'


def schema_tables(conn):
    return [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]


def table_columns(conn, name):
    return [row[1] for row in conn.execute(f'PRAGMA table_info({_identifier(name)})')]


def storage_definitions(conn):
    return {name: (kind, owner, sql) for kind, name, owner, sql in conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE type IN ('table','index')")}


def storage_sizes(conn):
    return {name: {'bytes': size, 'payload_bytes': payload, 'unused_bytes': unused}
            for name, size, payload, unused in conn.execute(
                'SELECT name,sum(pgsize),sum(payload),sum(unused) FROM dbstat GROUP BY name')}


def table_row_count(conn, name):
    return conn.execute(f'SELECT count(*) FROM {_identifier(name)}').fetchone()[0]


def runtime_file_storage(conn):
    count, size = conn.execute("SELECT count(*),coalesce(sum(byte_size),0) "
        "FROM collection_file_writes WHERE kind='runtime-metadata' AND file_status='ready' AND selected=1").fetchone()
    return {'selected_files': count, 'selected_bytes': size}


def user_version(conn):
    return conn.execute('PRAGMA user_version').fetchone()[0]


def provider_pilot_candidates(conn):
    from yt_playlist.repos.catalog_query import ENRICHMENT_RECORDINGS_SQL

    energy = 'c.energy' if 'energy' in table_columns(conn, 'catalog_tracks') else 'NULL'
    return [dict(row) for row in conn.execute(f'''SELECT c.id AS entry_id,c.recording_id,c.identity_key AS key,
        c.title,c.artist,c.album,c.mb_year,c.video_id,c.duration_s,c.genre,c.mb_recording_id,
        c.bpm,{energy} AS energy,c.danceability,c.instrumental,c.mood_acoustic,
        s.in_library AS library,s.in_discovery AS discovery,
        EXISTS(SELECT 1 FROM metadata_conflicts m WHERE (m.recording_id=c.recording_id OR m.entry_id=c.id)
            AND m.status='unresolved') AS has_conflict
        FROM catalog_tracks c JOIN ({ENRICHMENT_RECORDINGS_SQL}) s ON s.recording_id=c.recording_id
        WHERE c.available IS NOT 0 AND c.video_id IS NOT NULL
        AND length(c.title)>=3 AND length(c.artist)>=3 ORDER BY c.id''')]


def provider_pilot_identifiers(conn, recording):
    return [dict(row) for row in conn.execute('''SELECT scheme,entity_type,value,source,status
        FROM recording_identifiers WHERE recording_id=? ORDER BY id''', (recording,))]


def provider_pilot_observations(conn, recording):
    from yt_playlist.repos import metadata_runtime

    fields = {'bpm', 'energy', 'danceability', 'instrumental', 'mood_acoustic'}
    observations = []
    providers = conn.execute("SELECT provider FROM enrichment_provider_state WHERE recording_id=? "
                             "AND status<>'queued' ORDER BY provider", (recording,))
    for (provider,) in providers:
        document = metadata_runtime.alternatives(conn, recording, provider)
        values = [(field, value) for field, value in document.get('fields', {}).items()]
        values.extend((item[0], item[1]) for item in document.get('history', ()))
        for field, value in values:
            if field in fields and type(value) in (int, float):
                observations.append({'field': field, 'number_value': value, 'unit': None,
                                     'origin': 'provider', 'provider': provider})
    return observations
