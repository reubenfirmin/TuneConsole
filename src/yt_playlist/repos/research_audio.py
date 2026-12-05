"""SQLite reads for offline audio studies using captured library databases."""


def profile_count(conn):
    return conn.execute('SELECT COUNT(*) FROM rec_musical_profiles').fetchone()[0]


def measurement_count(conn):
    return conn.execute('SELECT COUNT(*) FROM measurements').fetchone()[0]


def measurement_ids(conn):
    return {row[0] for row in conn.execute('SELECT id FROM measurements')}


def measurement_source_counts(conn):
    return dict(conn.execute('SELECT source,COUNT(*) FROM recording_vibes GROUP BY source'))


def foreign_key_violations(conn):
    return conn.execute('PRAGMA foreign_key_check').fetchall()


def sample_file_references(conn):
    return conn.execute('SELECT id,run_id,point,video_id,filename FROM sample_attributes')


def sample_filenames(conn):
    return dict(conn.execute('SELECT id,filename FROM sample_attributes'))


def sampled_videos(conn):
    return {row[0] for row in conn.execute('SELECT DISTINCT video_id FROM sample_attributes')}


def complete_sample_runs(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(sample_attributes)')}
    ready = "WHERE file_status='ready'" if 'file_status' in columns else ''
    return conn.execute(
        'SELECT recording_id,run_id,MAX(captured_at) AS newest '
        f'FROM sample_attributes {ready} GROUP BY recording_id,run_id '
        'HAVING COUNT(DISTINCT point)=3 ORDER BY newest DESC').fetchall()


def samples_in_run(conn, recording_id, run_id):
    return conn.execute(
        'SELECT * FROM sample_attributes WHERE recording_id=? AND run_id=? ORDER BY captured_at,id',
        (recording_id, run_id)).fetchall()


def sample_filename(conn, sample_id):
    row = conn.execute('SELECT filename FROM sample_attributes WHERE id=?', (sample_id,)).fetchone()
    return row[0] if row is not None else None


def sample_files_in_run(conn, run_id):
    return conn.execute('SELECT id,filename FROM sample_attributes WHERE run_id=?', (run_id,))


def samples_for_videos(conn, videos):
    slots = ','.join('?' for _ in videos)
    return conn.execute(f'SELECT * FROM sample_attributes WHERE video_id IN ({slots}) '
                        'ORDER BY captured_at DESC,id DESC', videos)


def has_annotations(conn):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audio_annotations'").fetchone())


def legacy_annotation_rows(conn, taxonomy):
    labels = list(conn.execute('SELECT labels.*,COALESCE(runs.video_id,'
        '(SELECT video_id FROM sample_attributes WHERE run_id=labels.run_id '
        'ORDER BY captured_at DESC,id DESC LIMIT 1)) video_id '
        'FROM audio_session_labels labels LEFT JOIN audio_vibe_runs runs USING(run_id) '
        'WHERE labels.taxonomy_version=? ORDER BY labels.updated_at,labels.run_id', (taxonomy,)))
    earlier = conn.execute('SELECT COUNT(*) FROM audio_vibe_feedback').fetchone()[0]
    earlier += conn.execute('SELECT COUNT(*) FROM audio_vibe_labels').fetchone()[0]
    earlier += conn.execute('SELECT COUNT(*) FROM audio_session_labels WHERE taxonomy_version!=?',
                            (taxonomy,)).fetchone()[0]
    return labels, earlier


def checkpoint_samples(conn):
    return [dict(row) for row in conn.execute('SELECT * FROM sample_attributes ORDER BY captured_at,id')]


def checkpoint_legacy_labels(conn):
    return [dict(row) for row in conn.execute('SELECT * FROM audio_session_labels ORDER BY updated_at,run_id')]


def checkpoint_recordings(conn):
    return [dict(row) for row in conn.execute(
        'SELECT id,identity_key,title,artist FROM recordings '
        'WHERE id IN (SELECT recording_id FROM recording_vibes UNION SELECT recording_id FROM sample_attributes)')]


def checkpoint_predictions(conn):
    fits = [dict(row) for row in conn.execute('SELECT * FROM vibe_recording_fits ORDER BY recording_id,vibe')]
    predictions = [dict(row) for row in conn.execute('SELECT * FROM vibe_predictions WHERE id IN '
        '(SELECT prediction_id FROM recording_vibes WHERE prediction_id IS NOT NULL) ORDER BY id')]
    return fits, predictions


def checkpoint_measurements(conn, measurement_ids):
    return [dict(row) for row in conn.execute('''
        SELECT m.id,m.recording_id,m.vibe,m.score,m.support,m.source,v.value AS model_version,m.input_digest,m.measured_at
        FROM measurements m JOIN vibe_versions v ON v.id=m.model_version_id ORDER BY m.id''')
        if row['id'] in measurement_ids]


def focus_library_rows(conn, focus_version):
    from yt_playlist.repos.catalog_query import PLAYABLE_LIBRARY_SQL

    return conn.execute(f"""
        SELECT t.recording_id, t.mb_year, t.mb_recording_id,
               t.instrumental, t.mood_relaxed,
               EXISTS(SELECT 1 FROM recording_identifiers i
                      WHERE i.recording_id = t.recording_id AND i.value = t.mb_recording_id
                        AND i.scheme = 'musicbrainz' AND i.entity_type = 'recording'
                        AND i.source = 'acousticbrainz') AS confirmed_provider_mbid,
               CASE WHEN v.source = 'audio_measurement' AND instr(u.value, ?) > 0
                         THEN v.score END AS specialist
        FROM ({PLAYABLE_LIBRARY_SQL}) t
        LEFT JOIN recording_vibes v ON v.recording_id = t.recording_id AND v.vibe = 'concentrate'
        LEFT JOIN measurements m ON m.id = v.measurement_id
        LEFT JOIN vibe_versions u ON u.id = m.model_version_id
        ORDER BY t.recording_id
        """, (focus_version,)).fetchall()


def playable_library_videos(conn):
    from yt_playlist.repos.catalog_query import PLAYABLE_LIBRARY_SQL

    return conn.execute(f'SELECT recording_id,video_id FROM ({PLAYABLE_LIBRARY_SQL})').fetchall()


def library_source_counts(conn, *, model_hash=None):
    from yt_playlist.repos.catalog_query import LIBRARY_RECORDINGS_SQL

    version = 'AND inputs_version LIKE ?' if model_hash is not None else ''
    values = ('%/' + model_hash,) if model_hash is not None else ()
    return conn.execute('SELECT source,COUNT(DISTINCT recording_id) n FROM vibe_recording_fits '
                        f'WHERE recording_id IN (SELECT recording_id FROM ({LIBRARY_RECORDINGS_SQL})) '
                        f'{version} GROUP BY source', values).fetchall()


def latest_complete_library_runs(conn):
    from yt_playlist.repos.catalog_query import LIBRARY_RECORDINGS_SQL

    return conn.execute('WITH complete AS (SELECT recording_id,video_id,run_id,MAX(captured_at) captured '
        'FROM sample_attributes GROUP BY recording_id,video_id,run_id HAVING COUNT(*)=3), ranked AS ('
        'SELECT *,ROW_NUMBER() OVER (PARTITION BY recording_id ORDER BY captured DESC,video_id DESC,run_id DESC) n FROM complete) '
        f'SELECT * FROM ranked WHERE n=1 AND recording_id IN (SELECT recording_id FROM ({LIBRARY_RECORDINGS_SQL}))').fetchall()


def recording_fits(conn, recording_id):
    return conn.execute('SELECT vibe,score,source,inputs_version '
                        'FROM vibe_recording_fits WHERE recording_id=?', (recording_id,)).fetchall()
