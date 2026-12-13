"""Move sample and paid evidence to ID paths and embedding packs to digest paths."""
from pathlib import Path

from yt_playlist.repos import embedding_files, sample_files

_ACCESS_BACKUP_PREFIX = 'album-description:access:'
from .. import album_description_files, destination_schema, fao, file_paths
from ..schema_contract import MigrationError
from .managed_layout import superseded

NAME = 'audio_file_layout'
KINDS = ('recording', 'artist')


def predecessor(statements):
    old = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
           if sql.startswith(('CREATE TABLE ', 'CREATE INDEX '))}
    tables = {f'"{kind}_embedding_files"' for kind in KINDS}
    indexes = {f'ix_{kind}_embedding_files_publication' for kind in KINDS}
    result = []
    for sql in statements:
        name = sql.split(maxsplit=3)[2]
        if name in tables:
            sql = old[name]
        elif name in indexes:
            result.append(old[name.removesuffix('publication') + 'file_id'])
            sql += ' WHERE file_id IS NULL'
        result.append(sql)
    return tuple(result)


def _copy(source, target, digest, limit):
    if source.resolve() != source or target.resolve() != target:
        raise MigrationError('Unexpected link in installed file path')
    content = fao.read(source, max_bytes=limit, digest=digest)
    if target.exists():
        # A retry may find a finished copy from before the SQL transaction rolled back.
        if content.bytes != fao.read(target, max_bytes=limit).bytes:
            raise MigrationError('Installed file conflicts with its new location')
    else:
        fao.write(target, content)


def _check_hash_path(root, path, digest):
    if not file_paths.is_hex_id(digest, 64) or path != root / digest[:2] / (digest + '.json'):
        raise MigrationError('Unexpected installed evidence path')


def _samples(conn, context):
    rows = conn.execute('SELECT id,run_id,point,video_id,filename,content_digest FROM sample_attributes').fetchall()
    if not rows:
        return
    root = sample_files.directory(conn, getattr(conn, '_policy_memory_key', None))
    files = sample_files.SampleFiles(root)
    for identity, run_id, point, video_id, filename, digest in rows:
        source = Path(filename)
        target = sample_files.record_path(root, identity)
        if source == target:
            continue
        digest = digest or source.stem
        _check_hash_path(root, source, digest)
        _copy(source, target, digest, sample_files.MAX_BYTES)
        files.read(dict(id=identity, run_id=run_id, point=point, video_id=video_id,
                        filename=target, content_digest=digest))
        conn.execute('UPDATE sample_attributes SET filename=?,content_digest=? WHERE id=?',
                     (str(target), digest, identity))
        superseded(context, source)


def _descriptions(conn, context):
    root = album_description_files.directory(conn)
    rows = conn.execute('SELECT id,evidence_filename,evidence_digest FROM album_description_requests '
                        'WHERE evidence_filename IS NOT NULL ORDER BY id').fetchall()
    rows.extend(conn.execute('''
        SELECT ? || access.key, json_extract(access.value,'$.evidence_filename'),
               json_extract(access.value,'$.evidence_digest')
        FROM enrichment_provider_config AS config, json_each(config.description_access) AS access
        WHERE config.provider='deepseek' AND json_extract(access.value,'$.evidence_filename') IS NOT NULL
        ORDER BY access.key
    ''', (_ACCESS_BACKUP_PREFIX,)))
    next_id = 1 + max((file_paths.parse_sharded_id(path) or 0 for _, path, _ in rows), default=0)
    for key, filename, digest in rows:
        source = Path(filename)
        if file_paths.parse_sharded_id(source) is not None:
            continue
        _check_hash_path(root, source, digest)
        target = file_paths.sharded_id_path(next_id, root=root)
        next_id += 1
        _copy(source, target, digest, album_description_files.MAX_BYTES)
        album_description_files.read(target, digest)
        if isinstance(key, int):
            conn.execute('UPDATE album_description_requests SET evidence_filename=? WHERE id=?',
                         (str(target), key))
        else:
            access_key = key.removeprefix(_ACCESS_BACKUP_PREFIX)
            conn.execute("""
                UPDATE enrichment_provider_config SET description_access=
                    json_patch(description_access,json_object(:key,json_object('evidence_filename',:filename)))
                WHERE provider='deepseek' AND EXISTS (
                    SELECT 1 FROM json_each(description_access) AS access WHERE access.key=:key
                )
            """, {'key': access_key, 'filename': str(target)})
        superseded(context, source)


def _numeric_pack(root, kind, identity):
    return file_paths.sharded_id_path(identity, root=root, prefix=(kind, 'by-id'), suffix='.bin')


def installed_embedding_paths(conn):
    """Inventory both layouts when capturing a library before upgrade."""
    if not any(row[1] == 'file_id' for row in conn.execute('PRAGMA table_info(recording_embedding_files)')):
        yield from embedding_files.references(conn)
        return
    root = embedding_files.directory(conn)
    for kind in KINDS:
        for identity, digest in conn.execute(f'SELECT DISTINCT file_id,publication FROM {kind}_embedding_files'):
            yield (root / embedding_files.relative(kind, digest) if identity is None
                   else _numeric_pack(root, kind, identity))


def _embeddings(conn, context, kind, table):
    root = embedding_files.directory(conn)
    files = embedding_files.EmbeddingFiles(root)
    for identity, digest, dimensions, position in conn.execute(
            f'SELECT file_id,publication,dimensions,max(position) FROM {table} '
            'WHERE file_id IS NOT NULL GROUP BY file_id,publication,dimensions'):
        source = _numeric_pack(root, kind, identity)
        target = root / embedding_files.relative(kind, digest)
        _copy(source, target, digest.hex(), embedding_files.MAX_BYTES)
        files.read_many(kind, [(identity, None, dimensions, digest, position)])
    # Include abandoned numeric packs, which the digest collector will no longer visit.
    for path in (root / kind / 'by-id').glob('??/*.bin'):
        if (file_paths.parse_sharded_id(path, prefix=(kind, 'by-id'), suffix='.bin') is not None
                and path.is_file() and path.resolve() == path):
            superseded(context, path)


def install(conn, context):
    _samples(conn, context)
    _descriptions(conn, context)
    for kind in KINDS:
        table = f'{kind}_embedding_files'
        _embeddings(conn, context, kind, table)
        conn.execute(f'DROP INDEX ix_{table}_file_id')
        conn.execute(f'DROP INDEX ix_{table}_publication')
        conn.execute(f'ALTER TABLE {table} DROP COLUMN file_id')
        conn.execute(f'CREATE INDEX ix_{table}_publication ON {table}(publication)')
    # The saved scan position may point to one of the two retired numeric folders.
    cursor = embedding_files.directory(conn) / '.collect.json'
    if cursor.is_file() and cursor.resolve() == cursor and not fao.delete(cursor):
        raise MigrationError('Cannot reset the embedding collector')


def validate(conn):
    for kind in KINDS:
        if any(row[1] == 'file_id' for row in conn.execute(f'PRAGMA table_info({kind}_embedding_files)')):
            raise MigrationError('Numeric embedding file references remain')
