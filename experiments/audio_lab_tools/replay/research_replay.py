"""Read captured account schemas and update disposable copies for offline replay."""


def table_names(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _identifier(name):
    return '"' + name.replace('"', '""') + '"'


def start_snapshot(conn):
    conn.execute('PRAGMA query_only=ON')
    conn.execute('BEGIN')


def captured_schema_version(conn):
    return conn.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0]


def file_references(conn):
    columns, names = [], set()
    for table, in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        table_sql = _identifier(table)
        for field in conn.execute(f'PRAGMA table_info({table_sql})'):
            column = field[1]
            if 'filename' in column:
                columns.append([table, column])
                column_sql = _identifier(column)
                names.update(row[0] for row in conn.execute(
                    f'SELECT DISTINCT {column_sql} FROM {table_sql} WHERE {column_sql} IS NOT NULL') if row[0])
    return columns, names


def samples_by_id(conn):
    return conn.execute('SELECT * FROM sample_attributes ORDER BY id')


def remap_file_references(conn, columns, paths, samples):
    conn.create_function('replay_copied_path', 1, paths.get, deterministic=True)
    for table, column in columns:
        if (table, column) == ('sample_attributes', 'filename'):
            continue
        table, column = _identifier(table), _identifier(column)
        conn.execute(f'UPDATE {table} SET {column}=replay_copied_path({column}) '
                     f'WHERE replay_copied_path({column}) IS NOT NULL')
    columns_meta = {row[1] for row in conn.execute('PRAGMA table_info(sample_attributes)')}
    if 'recording_id' in columns_meta:
        from yt_playlist.repos import sample_identity
        sample_identity.remap_files(conn, samples)
    else:
        for filename, identity in samples:
            conn.execute(
                'UPDATE sample_attributes SET filename=? WHERE id=? AND filename IS NOT ?',
                (filename, identity, filename),
            )


def recording_metadata(conn):
    return {row['id']: dict(row) for row in conn.execute('SELECT id,identity_key,title,artist FROM recordings')}


def musical_profiles(conn):
    return conn.execute('SELECT identity_key,payload FROM rec_musical_profiles')


def direct_vibe_input_rows(conn):
    return {'recording_vibes': [dict(row) for row in conn.execute('SELECT * FROM recording_vibes')],
            'measurements': [dict(row) for row in conn.execute(
                'SELECT m.* FROM measurements m JOIN '
                '(SELECT DISTINCT measurement_id id FROM recording_vibes WHERE measurement_id IS NOT NULL) v USING(id)')]}


def sampled_recording_keys(conn):
    return [row[0] for row in conn.execute(
        'SELECT DISTINCT r.identity_key FROM sample_attributes s '
        'JOIN recordings r ON r.id=s.recording_id ORDER BY r.identity_key')]


def preparation_counts(conn, *, musical_first=False):
    tables = ('rec_musical_pending', 'rec_content_pending') if musical_first else (
        'rec_content_pending', 'rec_musical_pending')
    return {table: conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
            for table in (*tables, 'rec_vibe_pending')}


def annotation_context(conn):
    identities = dict(conn.execute('SELECT s.video_id,r.identity_key FROM track_sources s '
                                   'JOIN recordings r ON r.id=s.recording_id WHERE s.video_id IS NOT NULL'))
    tables = table_names(conn)
    artist_table = 'entry_artists' if 'entry_artists' in tables else 'track_artists'
    owner = 'catalog_entries' if 'catalog_entries' in tables else 'track_sources'
    artist_ids = {}
    for key, artist in conn.execute('SELECT DISTINCT r.identity_key,a.artist_id FROM recordings r '
            f'JOIN {owner} e ON e.recording_id=r.id JOIN {artist_table} a ON a.entry_id=e.id'):
        artist_ids.setdefault(key, []).append(artist)
    albums = {row[0]: row[1:] for row in conn.execute(
        'SELECT video_id,album,album_browse_id FROM track_sources WHERE video_id IS NOT NULL')}
    return identities, artist_ids, albums


def relation_names(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}


def owned_payload_references(conn):
    if 'recommendation_chunks' not in relation_names(conn):
        return []
    return [{'table': 'recommendation_chunks', 'key': identity, 'surface': surface,
             'chunk_key': key, 'filename': filename, 'digest': checksum, 'bytes': size}
            for identity, surface, key, filename, checksum, size in conn.execute(
                'SELECT id,surface,chunk_key,filename,content_digest,byte_size '
                'FROM recommendation_chunks ORDER BY id')]


def relocate_payload_references(conn, rows):
    for row in rows:
        if row['table'] != 'recommendation_chunks':
            raise ValueError('Unsupported payload reference table: ' + str(row['table']))
        conn.execute('UPDATE collection_file_writes SET chunk_filename=? WHERE chunk_id=?',
                     (row['filename'], row['key']))


def clear_derived_preparation(conn):
    from yt_playlist.repos import prepared_inputs
    ids = [row[0] for row in conn.execute('SELECT recording_id FROM prepared_recording_inputs WHERE recording_id IS NOT NULL')]
    prepared_inputs.retire(conn, ids)
    tables = ('recording_vibes', 'rec_vibe_pending', 'rec_musical_profiles',
              'rec_musical_source_profiles', 'rec_musical_pending', 'prepared_recording_inputs',
              'unresolved_preparation_inputs', 'rec_content_pending')
    deleted = {table: conn.execute(f'DELETE FROM {table}').rowcount for table in tables}
    deleted['prepared_recording_inputs'] += len(ids)
    deleted['content_embeddings'] = conn.execute(
        "DELETE FROM recording_embeddings WHERE space IN ('content_library','content_discovery')").rowcount
    conn.execute('UPDATE rec_musical_sources SET musical_profile_version=NULL,musical_profile_digest=NULL,'
                 'musical_profile_prepared_at=NULL,musical_profile_publication=NULL,musical_profile_size=NULL,'
                 'musical_profile_file_id=NULL,pending_position=id,pending_cursor=0,last_queue_position=id')
    return deleted


def initial_replay_counts(conn, *, include_profiles=False):
    tables = ('recordings', 'sample_attributes', 'measurements', 'predictions', 'recording_embeddings')
    if include_profiles:
        tables += ('rec_musical_profiles',)
    return {table: conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
            for table in (*tables, 'audio_annotations')}


def recording_sample_references(conn, identity_key):
    return conn.execute('SELECT id,filename FROM sample_attributes WHERE recording_id=('
                        'SELECT id FROM recordings WHERE identity_key=?)', (identity_key,)).fetchall()


def requeue_recording(conn, identity_key):
    conn.execute('INSERT INTO rec_content_pending(identity_key) VALUES (?) '
                 'ON CONFLICT(identity_key) DO UPDATE SET revision=revision+1', (identity_key,))


def annotation_count(conn):
    return conn.execute('SELECT COUNT(*) FROM audio_annotations').fetchone()[0]


def sample_count(conn):
    return conn.execute('SELECT COUNT(*) FROM sample_attributes').fetchone()[0]


def catalog_genres_by_recording(conn):
    conn.execute('PRAGMA query_only=ON')
    return conn.execute('SELECT identity_key,genre,mb_year FROM catalog_tracks ORDER BY id')
