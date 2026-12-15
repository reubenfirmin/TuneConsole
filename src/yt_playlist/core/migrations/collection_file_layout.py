"""Move installed collection and recommendation files to numeric receipts."""
import json
from pathlib import Path

from yt_playlist.core import collection_files, collection_recovery, fao, file_paths, recommendation_content
from yt_playlist.core.collection_owners import SYNC_ATTEMPT, TASTE_CONTROLS, OWNERS
from yt_playlist.core.file_paths import document_record_id as record_id
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import collection_documents, collection_recovery_epoch, model_state, spotify_records
from yt_playlist.repos import publication_files, recommendation_file_writes, recommendation_outputs

NAME = 'collection_file_layout'

_COLLECTIONS = (
    ('actions', 'id', '', "CASE WHEN kind='merge_draft' THEN 'action-draft' ELSE 'action' END"),
    ('action_steps', 'id', '', "'action-step'"),
    ('playlist_scopes', 'recipe_id', 'recipe_', "'playlist-recipe'"),
    ('playlist_scopes', 'canvas_id', 'canvas_', "'playlist-canvas'"),
    ('road_trip_recipes', 'draft_id', '', "'road-trip-draft'"),
    ('radio_sessions', 'id', '', "'radio-session'"),
    ('artists', 'id', 'discovery_', "'discovery-candidate'"),
)


def _hash_path(path, digest):
    return (file_paths.is_hex_id(digest, 64) and path.name == digest + '.json'
            and path.parent.name == digest[:2])


def read_old(filename, digest, size, *, kind, owner, with_age=False):
    if record_id(filename) is None and not _hash_path(Path(filename), digest):
        raise MigrationError('Invalid installed collection file path')
    return collection_files.read_document(filename, digest, size, kind=kind, owner=owner, with_age=with_age)


def _stored_references(conn):
    keys = {SYNC_ATTEMPT: ('library-sync', 1),
            **{key: (OWNERS[table], 1) for table, key in TASTE_CONTROLS.items()},
            **{key: ('taste-settings', kind) for kind, key in model_state.KEYS.items()}}
    for key, (kind, owner) in keys.items():
        row = conn.execute("SELECT value->>'recovery_filename',value->>'recovery_digest',value->>'recovery_bytes' "
                           'FROM settings WHERE key=?', (key,)).fetchone()
        if row and row[0]:
            yield key, kind, owner, *row
    for prefix in spotify_records.FILE_PREFIXES:
        kind = 'spotify-transfer' if prefix == spotify_records.TRANSFER else 'spotify-import'
        for key, raw in conn.execute('SELECT key,value FROM settings WHERE substr(key,1,?)=?', (len(prefix), prefix)):
            if key == prefix + 'next_id':
                continue
            value = json.loads(raw)
            owner = value.get('id')
            filename, digest, size = (value.get(field) for field in spotify_records.REFERENCE)
            if filename:
                yield key, kind, owner, filename, digest, size


def _collection(conn, kind, owner, filename, digest, size):
    state, age = read_old(filename, digest, size, kind=kind, owner=owner, with_age=True)
    reference = collection_documents.publish(conn, kind, owner, state, age=age)
    if reference[1:] != (digest, size) or collection_files.read(*reference, kind=kind, owner=owner) != state:
        raise MigrationError('Collection document changed during conversion')
    return reference[0]


def _collections(conn):
    changed = False
    for table, identity, prefix, kind in _COLLECTIONS:
        columns = ','.join(prefix + field for field in spotify_records.REFERENCE)
        for key, owner, document, filename, digest, size in conn.execute(
                f'SELECT id,{identity},{kind},{columns} FROM {table} WHERE {prefix}recovery_filename IS NOT NULL'):
            if record_id(filename) is not None:
                continue
            path = _collection(conn, document, owner, filename, digest, size)
            conn.execute(f'UPDATE {table} SET {prefix}recovery_filename=? WHERE id=?', (path, key))
            changed = True
    for key, kind, owner, filename, digest, size in _stored_references(conn):
        if record_id(filename) is None:
            path = _collection(conn, kind, owner, filename, digest, size)
            conn.execute("UPDATE settings SET value=json_set(value,'$.recovery_filename',?) WHERE key=?", (path, key))
            changed = True
    if changed:
        collection_recovery_epoch.changed(conn)


def _post_cutover(conn):
    return any(
        row[1] == 'receipt_subkind'
        for row in conn.execute('PRAGMA main.table_xinfo(collection_file_writes)')
    )


def _legacy_reserve_output(conn, owner, surface, key, integrity):
    return conn.execute(
        'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status) '
        "VALUES ('recommendation-output',json_array(COALESCE((SELECT seq FROM sqlite_sequence "
        "WHERE name='collection_file_writes'),0)+1,?,?,?),?,?,'pending') "
        "RETURNING json_extract(owner_id,'$[0]')",
        (owner, surface, key, *integrity),
    ).fetchone()[0]


def _legacy_complete_output(conn, identity, owner, surface, key, reference):
    if record_id(reference[0]) != identity:
        raise ValueError('Recommendation file reservation changed before completion')
    changed = conn.execute(
        "UPDATE collection_file_writes SET file_status='ready' "
        "WHERE kind='recommendation-output' AND json_extract(owner_id,'$[0]')=? "
        'AND owner_id=json_array(?,?,?,?) AND content_digest=? AND byte_size=? '
        "AND file_status='pending'",
        (identity, identity, owner, surface, key, *reference[1:]),
    ).rowcount
    if changed != 1:
        raise ValueError('Recommendation file reservation changed before completion')


def _legacy_save_display(conn, key, value):
    conn.execute(
        'UPDATE collection_file_writes SET display_key=NULL,display_manifest=NULL WHERE display_key=?',
        (key,),
    )
    prefix = next(prefix for prefix in publication_files.PREFIXES.values() if key.startswith(prefix))
    raw = json.dumps(value, separators=(',', ':'))
    if prefix == publication_files.REPORT:
        parts = [
            (value['surface'], str(position), *part[1:])
            for position, part in enumerate(value['parts'])
            if part is not None
        ]
        owner = 'recommendation_report_files'
    else:
        parts = [part[1:6] for part in value['files']]
        owner = 'home_display_files' if prefix == publication_files.HOME else 'listening_output_files'
    for surface, chunk, filename, digest, size in parts:
        identity = record_id(filename)
        if identity is not None and conn.execute(
            'UPDATE collection_file_writes SET display_key=?,display_manifest=? '
            "WHERE kind='recommendation-output' AND json_extract(owner_id,'$[0]')=? "
            "AND display_key IS NULL AND file_status='ready' "
            'AND owner_id->>1=? AND owner_id->>2=? AND owner_id->>3=? '
            'AND content_digest=? AND byte_size=?',
            (key, raw, identity, owner, surface, chunk, digest, size),
        ).rowcount:
            return
    if parts:
        raise ValueError('Prepared display requires a completed file receipt')
    if prefix != publication_files.LISTENING:
        raise ValueError('Prepared display requires at least one file')
    conn.execute(
        'INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',
        ('empty_listening_display:' + key.removeprefix(publication_files.LISTENING), raw),
    )


def _output(conn, owner, surface, key, filename, digest, size):
    if record_id(filename) is None and not _hash_path(Path(filename), digest):
        raise MigrationError('Invalid installed recommendation file path')
    encoded, age = recommendation_content.read_document(filename, digest, size, surface=surface,
                                                         chunk_key=key, with_age=True)
    files = recommendation_outputs.RecommendationFiles(recommendation_outputs.directory(conn))
    integrity = files.describe(encoded)
    if _post_cutover(conn):
        if owner == 'prepared_outputs':
            identity = recommendation_file_writes.reserve_output(conn, owner, surface, key, integrity)
        else:
            identity = recommendation_file_writes.reserve(conn, owner, surface, key, integrity)
        reference = files.publish_reserved(identity, encoded, expected=integrity, age=age)
        recommendation_file_writes.complete(conn, identity, owner, surface, key, reference)
    else:
        identity = _legacy_reserve_output(conn, owner, surface, key, integrity)
        reference = files.publish_reserved(identity, encoded, expected=integrity, age=age)
        _legacy_complete_output(conn, identity, owner, surface, key, reference)
    if recommendation_content.read_encoded(*reference, surface=surface, chunk_key=key) != encoded:
        raise MigrationError('Recommendation output changed during conversion')
    return reference[0]


def _displays(conn):
    has_manifest_col = any(
        row[1] == 'display_manifest'
        for row in conn.execute('PRAGMA main.table_xinfo(collection_file_writes)')
    )
    if not has_manifest_col:
        return
    post = _post_cutover(conn)
    for key, raw, kind in conn.execute('SELECT display_key,display_manifest,kind FROM collection_file_writes '
                                      'WHERE display_key IS NOT NULL').fetchall():
        manifest = json.loads(raw)
        report = key.startswith(publication_files.REPORT)
        index = 1 if report else 3
        owner = next(owner for owner, table in recommendation_outputs.PUBLICATION_TABLES.items()
                     if key.startswith(publication_files.PREFIXES[table]))
        changed = False
        for position, part in enumerate(manifest['parts' if report else 'files']):
            # A repeated edition could have shared its only file with the
            # previous edition, leaving the current manifest without a receipt.
            if part is None or (record_id(part[index]) is not None and (changed or kind != 'prepared-display')):
                continue
            surface, chunk = (manifest['surface'], str(position)) if report else part[1:3]
            part[index] = _output(conn, owner, surface, chunk, *part[index:index + 3])
            changed = True
        if changed:
            conn.execute("DELETE FROM collection_file_writes WHERE kind='prepared-display' AND display_key=?", (key,))
            if post:
                conn.execute(
                    'UPDATE collection_file_writes SET display_manifest=NULL WHERE display_key=?',
                    (key,),
                )
                publication_files.save(conn, key, manifest)
            else:
                _legacy_save_display(conn, key, manifest)


def _chunks(conn):
    # Keep chunk IDs, generation membership and rank intervals intact. These
    # chunks may belong to sealed generations, so do not republish the generation.
    columns = ('chunk_id,chunk_generation_id,chunk_filename,chunk_built_at,chunk_expires_at,'
               'chunk_pool_id,chunk_first_rank,chunk_last_rank')
    assign = ','.join(f'{column}=?' for column in columns.split(','))
    post = _post_cutover(conn)
    select_owner = 'owner_id,owner_revision' if post else 'owner_id->>2,owner_id->>3'
    id_col = 'subject_id' if post else 'owner_id->>0'
    for row in conn.execute(f"""SELECT id,{select_owner},content_digest,byte_size,{columns}
                                FROM collection_file_writes WHERE chunk_id IS NOT NULL""").fetchall():
        receipt, surface, key, digest, size, *fields = row
        if record_id(fields[2]) is not None:
            continue
        path = _output(conn, 'prepared_outputs', surface, key, fields[2], digest, size)
        fields[2] = path
        conn.execute('DELETE FROM collection_file_writes WHERE id=? AND display_key IS NULL', (receipt,))
        if conn.execute(f"UPDATE collection_file_writes SET {assign} "
                        f"WHERE kind='recommendation-output' AND {id_col}=?", (*fields, record_id(path))).rowcount != 1:
            raise MigrationError('Recommendation chunk lost its file receipt')


def install(conn, _context):
    _collections(conn)
    _displays(conn)
    _chunks(conn)
    for owner, (setting, surface) in recommendation_outputs.SAVED_OUTPUTS.items():
        legacy = conn.execute('SELECT value FROM settings WHERE key=?', (setting,)).fetchone()
        row = json.loads(legacy[0]) if legacy and legacy[0] is not None else recommendation_outputs.saved_reference(conn, owner)
        if row and record_id(row['filename']) is None:
            path = _output(conn, owner, surface, '', row['filename'], row['content_digest'], row['byte_size'])
            if legacy is not None:
                conn.execute("UPDATE settings SET value=json_set(value,'$.filename',?) WHERE key=?", (path, setting))
            else:
                from yt_playlist.repos import recommendation_output_records
                recommendation_output_records.save_reference(conn, owner, {**row, 'filename': path})
    conn.execute("DELETE FROM collection_file_writes WHERE kind IN ('prepared-output','prepared-display') "
                 'AND display_key IS NULL AND chunk_id IS NULL')


def validate(conn):
    if conn.execute("SELECT 1 FROM collection_file_writes WHERE kind IN ('prepared-output','prepared-display') "
                    'LIMIT 1').fetchone():
        raise MigrationError('Installed recommendation file references remain')


def cleanup(conn):
    """After commit, retire only hash-named files inside the two owner roots."""
    for root in (collection_recovery.directory(conn), recommendation_outputs.directory(conn)):
        if root.is_symlink():
            continue
        for shard in root.glob('[0-9a-f][0-9a-f]'):
            if shard.is_symlink() or not shard.is_dir():
                continue
            for path in shard.glob('*.json'):
                if _hash_path(path, path.stem) and not path.is_symlink() and path.is_file():
                    if not fao.delete(path) and path.exists():
                        raise MigrationError('Installed collection file still in use')
