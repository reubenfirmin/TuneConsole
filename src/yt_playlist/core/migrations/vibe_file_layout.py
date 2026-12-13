"""Upgrade archived model manifests and the prediction receipts that identify them."""
import hashlib
import json
from pathlib import Path

from yt_playlist.repos import provenance_file_writes as packs
from yt_playlist.repos import vibe_model_file_writes as models
from yt_playlist.repos import vibe_model_queries as queries
from .. import fao, file_collection, file_pack, file_paths, vibe_model_files as files
from ..evidence_ledger import canonical
from ..schema_contract import MigrationError

NAME = 'vibe_file_layout'
HEAD_PREFIX = 'rec_vibe_joint_head_'


def hash_path(generation):
    return file_paths.sharded_id_path(generation, prefix=(), hex_length=64)


def chunk_path(chunk):
    return Path(str(chunk // 256), f'{chunk}.json')


def installed_model_paths(conn):
    """Allow a private upgrade snapshot to include files from older releases."""
    root = file_paths.directory(conn, 'vibe-models')
    schema = dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE name IN "
        "('prediction_model_generations','vibe_definitions','vibe_model_file_writes','ix_vibe_model_file_identity')"))
    if 'prediction_model_generations' in schema:
        generations = conn.execute("SELECT DISTINCT g.generation FROM prediction_model_generations g "
            "JOIN prediction_provenance p ON p.prediction_id=g.prediction_id "
            "JOIN predictions pred ON pred.id=g.prediction_id JOIN recording_vibes rv ON rv.prediction_id=pred.id "
            "WHERE p.state='ready'")
    else:
        generations = conn.execute("SELECT DISTINCT p.model_generation FROM predictions p "
            "JOIN recording_vibes rv ON rv.prediction_id=p.id "
            "WHERE p.model_generation IS NOT NULL AND p.provenance_state='ready'")
    heads = (conn.execute("SELECT joint_head FROM vibe_definitions WHERE joint_head IS NOT NULL")
             if 'joint_head' in schema.get('vibe_definitions', '') else
             conn.execute("SELECT value FROM settings WHERE key GLOB ?", (HEAD_PREFIX + '*',)))
    selected = {generation.hex() for generation, in generations}
    selected.update(head for head, in heads if head)
    for generation in sorted(selected):
        if 'ix_vibe_model_file_identity' in schema:
            identity = models.selected(conn, generation)
        elif 'vibe_model_file_writes' in schema:
            row = conn.execute("SELECT id FROM vibe_model_file_writes WHERE generation=? AND file_status='ready' "
                               "ORDER BY id DESC LIMIT 1", (bytes.fromhex(generation),)).fetchone()
            identity = row[0] if row else None
        else:
            identity = None
        yield root / (files.relative(identity) if identity is not None else hash_path(generation))


def installed_provenance_paths(conn):
    root = file_paths.directory(conn, 'vibe-provenance')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(prediction_provenance)')}
    if columns:
        column = 'file_id' if 'file_id' in columns else 'NULL'
        sql = 'SELECT DISTINCT prediction_id/128,' + column + " FROM prediction_provenance WHERE state='ready'"
    else:
        sql = "SELECT DISTINCT id/128,provenance_file_id FROM predictions WHERE provenance_state='ready'"
    for chunk, identity in conn.execute(sql):
        yield root / (file_paths.sharded_id_path(identity) if identity is not None else chunk_path(chunk))


def _publish(source, target, raw):
    if target.resolve() != target:
        raise MigrationError('Unexpected link in Vibe archive destination')
    # A previous attempt can have published the new file before SQL rollback.
    if not target.exists():
        fao.write(target, source.replacing(raw))
    if fao.read(target, max_bytes=len(raw)).bytes != raw:
        raise MigrationError('Conflicting Vibe archive destination')


def _models(conn, context):
    from .managed_layout import superseded

    root = file_paths.directory(conn, 'vibe-models')
    required = set(queries.referenced_generations(conn))
    generations = required.union(row[0].hex() for row in conn.execute(
        "SELECT DISTINCT model_generation FROM predictions WHERE model_generation IS NOT NULL "
        "AND provenance_state='ready'"))
    renamed = {}
    for generation in sorted(generations):
        identity = models.selected(conn, generation)
        path = root / (files.relative(identity) if identity is not None else hash_path(generation))
        if path.resolve() != path:
            raise MigrationError('Unexpected link in Vibe model archive')
        # The collector may already have retired a superseded prediction's model.
        if generation not in required and not path.exists():
            continue
        source = fao.read(path, max_bytes=files.MAX_BYTES, digest=generation)
        raw = source.bytes
        if identity is not None:
            size, = conn.execute("SELECT byte_size FROM collection_file_writes WHERE kind='vibe-model' "
                                 "AND owner_id=?", (str(identity),)).fetchone()
            if len(raw) != size:
                raise MigrationError('Shared Vibe model differs from its recorded size')
        value = json.loads(raw)
        if value['format'] not in (1, 2, 3, 4) or value['format'] == 1 and len(value['inputs']) > 1024:
            raise MigrationError('Invalid Vibe model format')
        if value['format'] != 4 or any('version' in row or '/' in row['source'] for row in value['inputs']):
            value['format'] = 4
            for row in value['inputs']:
                row.pop('version', None)
                row['source'] = row['source'].split('/', 1)[0]
            digest, raw = files.encode(value)
            renamed[generation] = digest
        else:
            files.validate_manifest(value)
            digest = generation
            if identity is not None:
                continue
        new_id = models.reserve(conn, digest, len(raw))
        _publish(source, root / files.relative(new_id), raw)
        models.complete(conn, new_id, digest, len(raw))
        if identity is not None:
            models.delete_identities(conn, [identity])
            superseded(context, path)
    return renamed


def _pack(conn, context, root, chunk, identity, renamed):
    from .managed_layout import superseded

    digest = size = None
    if identity is None:
        path = root / chunk_path(chunk)
    else:
        path = root / file_paths.sharded_id_path(identity)
        reference = packs.file_reference(conn, identity)
        if not reference or reference[2] != 'ready':
            raise MigrationError('Vibe prediction pack is not ready')
        digest, size = reference[:2]
    if path.resolve() != path:
        raise MigrationError('Unexpected link in Vibe prediction archive')
    source = fao.read(path, max_bytes=file_pack.MAX_BYTES, digest=digest)
    raw = source.bytes
    data = json.loads(raw)
    records = data['calculations']
    if ((size is not None and len(raw) != size) or data['format'] != 1 or not isinstance(records, dict)
            or len(records) > file_pack.MAX_ROWS
            or any(int(key) // file_pack.MAX_ROWS != chunk for key in records)):
        raise MigrationError('Invalid Vibe prediction pack')
    kept, updates = {}, []
    start = chunk * file_pack.MAX_ROWS
    for pid, marker, length, generation in conn.execute(
            "SELECT id,provenance_fingerprint,provenance_bytes,model_generation FROM predictions "
            "WHERE id>=? AND id<? AND provenance_file_id IS ? AND provenance_state='ready'",
            (start, start + file_pack.MAX_ROWS, identity)):
        receipt = records[str(pid)]
        shared = files.is_receipt(receipt)
        expected = canonical(receipt if shared else sorted(receipt['inputs']))
        if (hashlib.sha256(expected).digest() != marker or len(canonical(receipt)) != length
                or shared != (generation is not None)
                or shared and generation.hex() != receipt['generation']):
            raise MigrationError('Vibe prediction differs from its original evidence')
        if shared and generation.hex() in renamed:
            receipt['generation'] = renamed[generation.hex()]
            marker = hashlib.sha256(canonical(receipt)).digest()
        kept[str(pid)] = receipt
        updates.append((marker, pid))
    raw = canonical({'format': 1, 'calculations': kept})
    file_pack.validate(raw, len(kept))
    record = {'digest': hashlib.sha256(raw).digest(), 'size': len(raw)}
    new_id, = packs.reserve(conn, [record])
    _publish(source, root / file_paths.sharded_id_path(new_id), raw)
    packs.complete(conn, [{**record, 'file_id': new_id}])
    conn.executemany('UPDATE predictions SET provenance_file_id=?,provenance_fingerprint=? WHERE id=?',
                     ((new_id, marker, pid) for marker, pid in updates))
    if identity is not None:
        conn.execute("UPDATE predictions SET provenance_file_id=NULL WHERE provenance_file_id=? "
                     "AND provenance_state='expired'", (identity,))
        conn.execute("DELETE FROM collection_file_writes WHERE kind='prediction-provenance' AND file_address=?",
                     (identity,))
        superseded(context, path)


def install(conn, context):
    renamed = _models(conn, context)
    root = file_paths.directory(conn, 'vibe-provenance')
    pending = set(conn.execute("SELECT DISTINCT id/128,provenance_file_id FROM predictions "
        "WHERE provenance_state='ready' AND provenance_file_id IS NULL"))
    for generation in renamed:
        pending.update(conn.execute("SELECT DISTINCT id/128,provenance_file_id FROM predictions "
            "WHERE provenance_state='ready' AND model_generation=?", (bytes.fromhex(generation),)))
    for chunk, identity in sorted(pending, key=lambda row: (row[0], row[1] or 0)):
        _pack(conn, context, root, chunk, identity, renamed)
    for old, new in renamed.items():
        conn.execute('UPDATE vibe_definitions SET joint_head=? WHERE joint_head=?', (new, old))
        conn.execute('UPDATE predictions SET model_generation=? WHERE model_generation=?',
                     (bytes.fromhex(new), bytes.fromhex(old)))


def validate(conn):
    if conn.execute("SELECT 1 FROM predictions WHERE provenance_state='ready' "
                    "AND provenance_file_id IS NULL LIMIT 1").fetchone():
        raise MigrationError('Vibe predictions still require implicit files')


def cleanup(conn):
    for domain, cursor in (('vibe-models', '.collection.json'), ('vibe-provenance', '.record-collection.json')):
        root = file_paths.directory(conn, domain)
        if root.resolve() != root:
            raise MigrationError('Unexpected link in Vibe archive')
        if (root / cursor).exists() and not fao.delete(root / cursor):
            raise MigrationError('Cannot retire Vibe file collection cursor')
        for path in file_collection.walk_entries(root, max_depth=1):
            if path is None:
                continue
            if domain == 'vibe-models':
                old = file_paths.is_hex_id(path.stem, 64) and path == root / hash_path(path.stem)
            else:
                old = path.stem.isascii() and path.stem.isdecimal() and path == root / chunk_path(int(path.stem))
            if old and not fao.delete(path):
                raise MigrationError('Cannot retire Vibe archive file')
