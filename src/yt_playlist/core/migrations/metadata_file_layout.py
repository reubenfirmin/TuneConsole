"""Move installed musical-profile packs and revision files to SQL file IDs."""
import hashlib
import json
from collections import defaultdict
from itertools import batched, groupby
from pathlib import Path

from yt_playlist.core import fao, file_paths, metadata_file_contract as contract
from yt_playlist.core.metadata_contract import EXPIRY
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import (metadata_file_writes, metadata_runtime_files, profile_file_references,
                               profile_file_writes, profile_files)

NAME = 'metadata_file_layout'
_PROFILES = {'recording': ('recordings', 'id'), 'source': ('rec_musical_sources', 'source_key')}
INDEXES = tuple(f'ix_{table}_musical_profile_publication' for table, _ in _PROFILES.values())


def predecessor(statements):
    return (*statements, *(
        f'CREATE INDEX {name} ON {table}(musical_profile_publication) '
        'WHERE musical_profile_file_id IS NULL AND musical_profile_publication IS NOT NULL'
        for name, (table, _) in zip(INDEXES, _PROFILES.values(), strict=True)))


def profile_path(root, kind, digest):
    if kind not in _PROFILES or not isinstance(digest, bytes) or len(digest) != 32:
        raise MigrationError('Invalid installed profile publication')
    return root / kind / digest.hex()[:2] / (digest.hex() + '.json')


def installed_profile_paths(conn):
    """Capture an installed database before upgrading its private copy."""
    from yt_playlist.core.schema_contract import tokens
    from yt_playlist.repos.schema_inspection import definitions
    root = profile_files.directory(conn)
    if profile_file_references.available(conn):
        selected = profile_file_references.selected_documents(conn)
    else:
        selected = []
        for kind in _PROFILES:
            table = f'{kind}_profile_files'
            sql = definitions(conn, [table]).get(table)
            if sql:
                column = 'file_id' if 'file_id' in tokens(sql) else 'NULL'
                selected.extend((kind, *row) for row in conn.execute(
                    f'SELECT DISTINCT publication,{column} FROM {table}'))
    for kind, digest, file_id in selected:
        yield (root / file_paths.profile_record_path(kind, file_id) if file_id is not None
               else profile_path(root, kind, digest))


def metadata_path(root, kind, owner, revision):
    contract.owner_key(kind, owner)
    parts = [hashlib.sha256(key.encode()).hexdigest() if isinstance(key, str) else str(key)
             for key in owner]
    return root / Path(kind, parts[0][-2:].zfill(2), *parts, contract.revision_key(revision) + '.json')


def _post_cutover(conn):
    return any(
        row[1] == 'receipt_subkind'
        for row in conn.execute('PRAGMA main.table_xinfo(collection_file_writes)')
    )


def _legacy_owner_key(kind, owner):
    contract.owner_key(kind, owner)
    return json.dumps(list(owner), separators=(',', ':'), ensure_ascii=False)


def _legacy_reference(conn, kind, owner, revision):
    if revision is None:
        return None
    row = conn.execute(
        'SELECT file_address,content_digest,byte_size FROM collection_file_writes '
        "WHERE kind='runtime-metadata' AND owner_id->>0=? AND metadata_owner_key=? "
        'AND owner_id->>2=? AND selected=1',
        (kind, _legacy_owner_key(kind, owner), contract.revision_key(revision)),
    ).fetchone()
    return tuple(row) if row else None


def _legacy_reserve(conn, record):
    subject = None if record['kind'] == 'native' else record['owner'][0]
    return conn.execute(
        'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status) '
        "VALUES ('runtime-metadata',json_array(?,?,?,?),?,?,'pending')",
        (
            record['kind'],
            _legacy_owner_key(record['kind'], record['owner']),
            contract.revision_key(record['revision']),
            subject,
            record['digest'],
            record['size'],
        ),
    ).lastrowid


def _legacy_complete(conn, record, *, kind, owner, revision):
    if (record['kind'], tuple(record['owner']), record['revision']) != (kind, tuple(owner), revision):
        raise ValueError('Runtime metadata file belongs to a different head')
    mkey = _legacy_owner_key(kind, owner)
    rev = contract.revision_key(revision)
    changed = conn.execute(
        "UPDATE collection_file_writes SET file_status='ready' "
        "WHERE kind='runtime-metadata' AND file_address=? AND owner_id->>0=? "
        "AND metadata_owner_key=? AND owner_id->>2=? AND content_digest=? AND byte_size=? AND file_status='pending'",
        (record['file_id'], kind, mkey, rev, record['digest'], record['size']),
    ).rowcount
    if changed != 1:
        raise ValueError('Runtime metadata file reservation changed before completion')
    if kind == 'alternatives':
        conn.execute(
            "UPDATE collection_file_writes SET selected=0 WHERE kind='runtime-metadata' "
            "AND owner_id->>0='alternatives' AND metadata_owner_key=? AND selected=1 AND file_address<>?",
            (mkey, record['file_id']),
        )
    else:
        conn.execute(
            "UPDATE collection_file_writes SET selected=0 WHERE kind='runtime-metadata' "
            'AND owner_id->>0=? AND metadata_owner_key=? AND owner_id->>2=? AND selected=1',
            (kind, mkey, rev),
        )
    conn.execute(
        "UPDATE collection_file_writes SET selected=1 WHERE kind='runtime-metadata' AND file_address=?",
        (record['file_id'],),
    )


def installed_metadata_paths(conn, revisions):
    root = metadata_runtime_files.directory(conn)
    post = _post_cutover(conn)
    lookup = metadata_file_writes.reference if post else _legacy_reference
    for kind, owner, revision, required in revisions:
        ref = lookup(conn, kind, owner, revision)
        yield (contract.record_path(root, ref[0]) if ref else metadata_path(root, kind, owner, revision)), required
    history_pred = "receipt_subkind='history'" if post else "owner_id->>0='history'"
    for identity, in conn.execute(
        'SELECT file_address FROM collection_file_writes '
        f"WHERE kind='runtime-metadata' AND selected=1 AND {history_pred}"
    ):
        yield contract.record_path(root, identity), True
    for path in (root / 'history').glob('??/*/1.json'):
        if path.parent.name.isdecimal() and int(path.parent.name) > 0:
            if path == metadata_path(root, 'history', (int(path.parent.name),), 1):
                yield _checked(path), True


def _checked(path):
    if path.resolve() != path:
        raise MigrationError(f'Unexpected link in managed file path {path}')
    return path


def _profiles(conn):
    root = profile_files.directory(conn)
    port = profile_files.ProfileFiles(root)
    for kind, (table, key) in _PROFILES.items():
        packs = conn.execute(f'SELECT DISTINCT musical_profile_publication FROM {table} '
                             'WHERE musical_profile_file_id IS NULL AND musical_profile_publication IS NOT NULL'
                             ).fetchall()
        for digest, in packs:
            path = _checked(profile_path(root, kind, digest))
            content = fao.read_asset(path, max_bytes=profile_files.MAX_BYTES, digest=digest.hex())
            raw = content.bytes
            file_id, = profile_file_writes.reserve(conn, [
                {'kind': kind, 'digest': digest, 'size': len(raw)}])
            fao.write(_checked(root / file_paths.profile_record_path(kind, file_id)), content.replacing(raw))
            rows = conn.execute(f'SELECT {key},musical_profile_size,musical_profile_version,'
                                f'musical_profile_digest FROM {table} '
                                'WHERE musical_profile_publication=? AND musical_profile_file_id IS NULL',
                                (digest,)).fetchall()
            # A pack can include retired owners. Keep its bytes intact, checking
            # every still-selected body against the SQL head on the new path.
            port.read_page(kind, [(owner, '', version, body_digest, owner, (digest, file_id), size)
                                  for owner, size, version, body_digest in rows])
            profile_file_writes.complete(conn, kind, [
                (owner, owner, digest, size, version, body_digest, file_id, len(raw))
                for owner, size, version, body_digest in rows])
            conn.execute(f'UPDATE {table} SET musical_profile_file_id=? '
                         'WHERE musical_profile_publication=? AND musical_profile_file_id IS NULL',
                         (file_id, digest))


def _old_documents(root, kind):
    directory = _checked(root / kind)
    pattern = '??/*/*/*.json' if kind == 'alternatives' else '??/*/*.json'
    for path in directory.glob(pattern):
        if not path.is_file():
            continue
        content = fao.read_asset(_checked(path), max_bytes=contract.MAX_BYTES)
        raw = content.bytes
        decoded = json.loads(raw)
        # XXX: legacy metadata-runtime v1 {body, sha256} envelope reader in migration layout (#2628)
        body = decoded['body'] if isinstance(decoded, dict) and 'body' in decoded else decoded
        owner, revision = tuple(body['owner']), body['revision']
        if path == metadata_path(root, kind, owner, revision):
            yield path, owner, revision, content.replacing(raw)


def _move_metadata(conn, kind, owner, revision, content):
    raw = content.bytes
    metadata_runtime_files.verified_data(raw, kind, owner, revision)
    record = dict(kind=kind, owner=owner, revision=revision, size=len(raw),
                  digest=hashlib.sha256(raw).hexdigest())
    post = _post_cutover(conn)
    record['file_id'] = (
        metadata_file_writes.reserve(conn, record) if post else _legacy_reserve(conn, record)
    )
    path = _checked(contract.record_path(metadata_runtime_files.directory(conn), record['file_id']))
    fao.write(path, content.replacing(raw))
    if fao.read(path, max_bytes=contract.MAX_BYTES, digest=record['digest']).bytes != raw:
        raise MigrationError('Metadata document changed during file conversion')
    if post:
        metadata_file_writes.complete(conn, record, kind=kind, owner=owner, revision=revision)
    else:
        _legacy_complete(conn, record, kind=kind, owner=owner, revision=revision)


def _metadata(conn):
    root = metadata_runtime_files.directory(conn)
    post = _post_cutover(conn)
    lookup = metadata_file_writes.reference if post else _legacy_reference
    for kind, rows in groupby(metadata_runtime_files.references(conn), key=lambda row: row[0]):
        for page in batched(rows, 256):
            if post:
                selected = metadata_file_writes.references(conn, kind, [(o, rev) for _, o, rev, _ in page])
            else:
                selected = {(o, rev): _legacy_reference(conn, kind, o, rev) for _, o, rev, _ in page}
            for _, owner, revision, required in page:
                if selected[owner, revision]:
                    continue
                path = _checked(metadata_path(root, kind, owner, revision))
                try:
                    _move_metadata(conn, kind, owner, revision, fao.read_asset(path, max_bytes=contract.MAX_BYTES))
                except FileNotFoundError:
                    if not required and not path.exists():
                        continue
                    raise MigrationError(f'Missing metadata document while converting {path}') from None
    # The old observation archive has no separate SQL heads.
    for _, owner, revision, content in _old_documents(root, 'history'):
        if not lookup(conn, 'history', owner, revision):
            _move_metadata(conn, 'history', owner, revision, content)


def install(conn, _context):
    _profiles(conn)
    _metadata(conn)
    conn.execute("UPDATE settings SET value=json_remove(value,'$.gc_shard') "
                 "WHERE key=? AND json_type(value,'$.gc_shard') IS NOT NULL", (EXPIRY,))
    for name in INDEXES:
        conn.execute(f'DROP INDEX "{name}"')


def validate(conn):
    for table, _ in _PROFILES.values():
        if conn.execute(f'SELECT 1 FROM {table} WHERE musical_profile_version IS NOT NULL '
                        'AND musical_profile_file_id IS NULL LIMIT 1').fetchone():
            raise MigrationError('Musical profile without a file ID')


def cleanup(conn):
    """Retire recognized installed files only after the new heads have committed."""
    root = profile_files.directory(conn)
    # The saved prefix is an index into the former four-directory traversal.
    for name in ('.collection.json', '.collection-v2.json'):
        checkpoint = _checked(root / name)
        if checkpoint.exists() and not fao.delete(checkpoint):
            raise MigrationError(f'Cannot retire installed profile checkpoint at {checkpoint}')
    selected = defaultdict(list)
    for kind, digest, identity in profile_file_references.selected_documents(conn):
        selected[kind, digest.hex()].append(identity)
    for kind in _PROFILES:
        directory = _checked(root / kind)
        for shard in directory.glob('??'):
            if shard.is_symlink() or not file_paths.is_shard_dir(shard.name):
                continue
            for path in shard.glob('*.json'):
                if (not path.is_symlink() and file_paths.is_hex_id(path.stem, 64)
                        and path.stem.startswith(shard.name)):
                    # A pack could already have an ID before this upgrade.
                    for identity in selected.get((kind, path.stem), ()):
                        target = _checked(root / file_paths.profile_record_path(kind, identity))
                        _, digest = fao.read(target, max_bytes=profile_files.MAX_BYTES).digest
                        if digest != path.stem:
                            raise MigrationError(f'Changed profile replacement at {target}')
                    if not fao.delete(_checked(path)):
                        raise MigrationError(f'Cannot retire installed profile at {path}')
    root = metadata_runtime_files.directory(conn)
    lookup = metadata_file_writes.reference if _post_cutover(conn) else _legacy_reference
    for kind in contract.KINDS:
        for path, owner, revision, content in _old_documents(root, kind):
            metadata_runtime_files.verified_data(content.bytes, kind, owner, revision)
            ref = lookup(conn, kind, owner, revision)
            if ref:
                _checked(contract.record_path(root, ref[0]))
                metadata_runtime_files.read_at(root, kind, owner, revision, reference=ref)
            if not fao.delete(path, expected=content.info.identity):
                raise MigrationError(f'Cannot retire installed metadata at {path}')
