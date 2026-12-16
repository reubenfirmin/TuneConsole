"""Queries for historical controls and diagnostics on disposable research databases."""
import sqlite3

from experiments.audio_lab_tools.support.research_metadata import table_row_count


def table_counts(conn, tables):
    return {table: table_row_count(conn, table) for table in tables}


def query_plan(conn, statement, parameters):
    # Use a base cursor to keep EXPLAIN out of the measurements it describes.
    return [row[3] for row in sqlite3.Cursor(conn).execute('EXPLAIN QUERY PLAN ' + statement, parameters)]


def legacy_artist_first_play(conn):
    from yt_playlist.repos.catalog_query import EXPLICIT_TRACKS_SQL

    return conn.execute(f"""
        WITH explicit_tracks AS ({EXPLICIT_TRACKS_SQL})
        SELECT t.artist,MIN(fp.first_day),MIN(fp.first_ts),
          (SELECT fp2.source FROM trend_first_play fp2
           JOIN explicit_tracks t2 ON t2.identity_key=fp2.id_key
           WHERE fp2.kind='track' AND t2.artist=t.artist
           ORDER BY fp2.first_ts LIMIT 1)
        FROM trend_first_play fp JOIN explicit_tracks t ON t.identity_key=fp.id_key
        WHERE fp.kind='track' AND t.artist<>'' GROUP BY t.artist""").fetchall()


def legacy_artist_ledger(trends, start, end):
    from yt_playlist.repos.catalog_query import EXPLICIT_TRACKS_SQL

    fragment, values = trends._generated_filter(True)
    return trends.conn.execute(
        f"WITH explicit_tracks AS ({EXPLICIT_TRACKS_SQL}) SELECT a,COUNT(*) FROM ("
        "SELECT (SELECT MIN(t.artist) FROM explicit_tracks t WHERE t.identity_key=pe.identity_key) a "
        f"FROM play_events pe WHERE pe.played_at>=? AND pe.played_at<?{fragment}) "
        "WHERE a IS NOT NULL AND a<>'' GROUP BY a", [start, end, *values]).fetchall()


def queue_provider_refresh(conn, provider, fingerprint):
    conn.execute(
        "INSERT INTO enrichment_provider_config(provider,fingerprint,status) "
        "VALUES (?,?,'available') ON CONFLICT(provider) DO UPDATE "
        "SET fingerprint=excluded.fingerprint,status=excluded.status", (provider, fingerprint))
    conn.execute(
        "INSERT INTO enrichment_provider_state "
        "(recording_id,provider,cycle,at,status,failures,retry_at,error,queued) "
        "SELECT id,?,-1,0,'queued',0,0,'',1 FROM recordings WHERE first_enriched_at IS NOT NULL "
        "ON CONFLICT(recording_id,provider) DO UPDATE SET queued=1", (provider,))


def queued_provider_jobs(conn):
    return conn.execute('SELECT count(*) FROM enrichment_provider_state WHERE queued=1').fetchone()[0]


def queue_container_totals(repository, name):
    relation = {
        'listening_totals': 'plays', 'playlist_totals': 'pl_plays',
        'album_totals': 'al_plays', 'artist_totals': 'ar_plays',
    }[name]
    ctes = repository._QUEUE_CTES.format(album_tracks=repository.album_tracks_table)
    return [tuple(row) for row in repository.conn.execute(ctes + f'SELECT COUNT(*),SUM(c) FROM {relation}')]


def recording_artists(conn):
    return conn.execute(
        'SELECT r.identity_key,COALESCE(a.redirect_artist_id,a.id) '
        'FROM entry_artists t JOIN track_sources e ON e.id=t.entry_id '
        'JOIN recordings r ON r.id=e.recording_id JOIN artists a ON a.id=t.artist_id')


def recording_albums(conn):
    return conn.execute(
        'SELECT r.identity_key,t.album_id FROM album_tracks t '
        'LEFT JOIN track_sources e ON e.id=t.entry_id '
        'JOIN recordings r ON r.id=COALESCE(e.recording_id,t.recording_id)')


def musical_catalog(conn):
    return conn.execute(
        'SELECT identity_key AS key,video_id,title,artist,album,genre,mb_year AS year,'
        'bpm,energy,instrumental,duration_s FROM catalog_tracks '
        'WHERE video_id IS NOT NULL AND available IS NOT 0 ORDER BY id')


def metadata_evidence(conn):
    import json
    from yt_playlist.core.native_metadata_policy import source_key as native_source_key
    from yt_playlist.repos import metadata_runtime_files

    for provider, scope, entity, revision in conn.execute(
            'SELECT provider,scope,entity_id,revision FROM rec_musical_sources WHERE revision IS NOT NULL'):
        document = metadata_runtime_files.read(conn, 'native', (native_source_key(provider, scope, entity),), revision)
        for value in document.get('observations', {}).values():
            provenance = value.get('provenance')
            if provenance:
                yield provider, json.dumps(provenance, separators=(',', ':'))


def musical_profile_versions(conn):
    return dict(conn.execute('SELECT version,COUNT(*) FROM rec_musical_profiles GROUP BY version'))


def discovered_keys(conn):
    return {row[0] for row in conn.execute('SELECT identity_key FROM discovered_tracks')}


def provider_pilot_catalog(conn):
    return conn.execute(
        'SELECT identity_key AS key,title,artist,album,mb_year AS year,mb_recording_id,genre,video_id,'
        'duration_s,bpm,energy,danceability,instrumental FROM catalog_tracks '
        'WHERE available IS NOT 0 AND video_id IS NOT NULL')


def recording_generation_settings(conn):
    return dict(conn.execute(
        "SELECT key,value FROM settings WHERE key IN "
        "('rec_fit_inputs','rec_content_model','rec_content_generation',"
        "'rec_content_genre_revision','rec_content_inputs','rec_artist_fit_inputs',"
        "'rec_artist_content_model','rec_mode_fit_inputs','rec_refresh_version')"))


_VECTOR_KEYS = {
    'rec_vectors': 'identity_key', 'rec_content_vectors': 'identity_key',
    'rec_discovered_content_vectors': 'identity_key', 'rec_artist_vectors': 'artist',
    'rec_artist_content_vectors': 'artist',
}


def replace_generation_vectors(conn, vectors):
    """Pre-#252 writer used as the control for atomic publication measurements."""
    for table, rows in vectors.items():
        column = _VECTOR_KEYS[table]
        conn.execute(f'DELETE FROM {table}')
        conn.executemany(f'INSERT INTO {table}({column},vec) VALUES (?,?)', rows)


def generation_vectors(conn, table):
    return dict(conn.execute(f'SELECT {_VECTOR_KEYS[table]},vec FROM {table}'))


def drop_snapshot_revision_triggers(conn):
    """Measure the control without connection-local revision tracking."""
    names = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_temp_schema WHERE type='trigger' AND name LIKE 'snapshot_revision_%'")]
    for name in names:
        conn.execute('DROP TRIGGER temp."' + name.replace('"', '""') + '"')
