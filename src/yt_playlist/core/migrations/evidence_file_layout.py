"""Give retained listening evidence a selected file address before retiring digest names."""
import hashlib
import json

from yt_playlist.core import evidence_ledger, fao, file_collection, file_paths
from yt_playlist.core.evidence_paths import KINDS, MAX_BYTES, maintenance_path, record_key, record_path
from yt_playlist.core.evidence_retirement import Retirements
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import evidence_file_writes as writes, playback_bindings

NAME = 'evidence_file_layout'


def installed_records(root):
    if root.is_symlink():
        return
    for path in file_collection.walk_entries(root, max_depth=2):
        if (path and path.suffix == '.json' and path.parents[2] == root and path.parts[-3] in KINDS
                and file_paths.is_hex_id(path.stem, 64) and path.parent.name == path.stem[:2]):
            yield path.parts[-3], path


def _post_cutover(conn):
    return any(
        row[1] == 'receipt_subkind'
        for row in conn.execute('PRAGMA main.table_xinfo(collection_file_writes)')
    )


def _legacy_references(conn, keys):
    result = {}
    for kind, key in keys:
        row = conn.execute(
            "SELECT file_address,content_digest,byte_size FROM collection_file_writes "
            "WHERE kind='listening-evidence' AND selected=1 AND owner_id=json_array(?,?)",
            record_key(kind, key),
        ).fetchone()
        if row:
            result[(kind, str(key))] = tuple(row)
    return result


def _legacy_reserve(conn, records):
    result = {}
    for (kind, key), (digest, size) in records.items():
        identity = conn.execute(
            'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status) '
            "VALUES ('listening-evidence',json_array(?,?),?,?,'pending')",
            (*record_key(kind, key), digest, size),
        ).lastrowid
        result[(kind, str(key))] = identity, digest, size
    return result


def _legacy_complete(conn, records):
    for (kind, key), (identity, digest, size) in records.items():
        changed = conn.execute(
            "UPDATE collection_file_writes SET file_status='ready' "
            "WHERE kind='listening-evidence' AND file_address=? AND owner_id=json_array(?,?) "
            "AND content_digest=? AND byte_size=? AND file_status='pending'",
            (identity, *record_key(kind, key), digest, size),
        ).rowcount
        if changed != 1:
            raise ValueError('Listening evidence differs from its reservation')
        conn.execute(
            "UPDATE collection_file_writes SET selected=0 WHERE kind='listening-evidence' "
            'AND owner_id=json_array(?,?) AND selected=1',
            record_key(kind, key),
        )
        conn.execute(
            "UPDATE collection_file_writes SET selected=1 WHERE kind='listening-evidence' AND file_address=?",
            (identity,),
        )


def _legacy_attach_playback(conn, identity, response):
    coordinates = playback_bindings.coordinates(response)
    if coordinates is None:
        return
    from yt_playlist.repos import playlist_scopes
    account, playlist, video, at = coordinates
    scope = playlist_scopes.resolve(conn, playlist, None if playlist.startswith('@playlist:') else account)
    if scope is None:
        return
    conn.execute(
        'UPDATE collection_file_writes SET playback_account_id=?,playback_scope_id=?,'
        'playback_video_id=?,playback_at=? '
        "WHERE kind='listening-evidence' AND owner_id->>0='response' AND file_address=? AND file_status='ready'",
        (account, scope, video, at, identity),
    )


def _convert(conn, root, kind, path):
    source = fao.read_asset(path, max_bytes=MAX_BYTES)
    data = source.bytes
    digest = hashlib.sha256(data).hexdigest()
    value = json.loads(data)
    if kind == 'artifact':
        identity = digest
    else:
        identity = value.get('source_context' if kind == 'checkpoint' else 'id')
    if identity is None or hashlib.sha256(str(identity).encode()).hexdigest() != path.stem:
        raise MigrationError(f'Listening evidence identity differs from its filename: {path}')
    key = record_key(kind, identity)
    post = _post_cutover(conn)
    existing = writes.references(conn, [key]) if post else _legacy_references(conn, [key])
    receipt = existing or (
        writes.reserve(conn, {key: (digest, len(data))})
        if post
        else _legacy_reserve(conn, {key: (digest, len(data))})
    )
    address, expected, size = receipt[key]
    target = record_path(root, kind, address)
    if target.resolve() != target:
        raise MigrationError('Invalid listening evidence destination')
    if (digest, len(data)) != (expected, size):
        raise MigrationError(f'Conflicting listening evidence: {path}')
    if not existing or not target.exists():
        fao.write(target, source.replacing(data))
    if fao.read(target, max_bytes=MAX_BYTES, digest=digest).bytes != data:
        raise MigrationError(f'Listening evidence copy differs: {path}')
    if not existing:
        if post:
            writes.complete(conn, receipt, {})
        else:
            _legacy_complete(conn, receipt)
        if kind == 'response' and playback_bindings.coordinates(value) is not None:
            if post:
                playback_bindings.attach(conn, address, value)
            else:
                _legacy_attach_playback(conn, address, value)
            legacy = conn.execute('SELECT value FROM settings WHERE key=?', (playback_bindings.KEY,)).fetchone()
            if legacy and legacy[0]:
                from yt_playlist.repos import playlist_scopes
                account, playlist, video, at = playback_bindings.coordinates(value)
                scope = playlist_scopes.resolve(conn, playlist, None if playlist.startswith('@playlist:') else account)
                remaining = [row for row in json.loads(legacy[0]) if (
                    row['account_id'], row['playlist_scope_id'], row['video_id'], row['bound_at'],
                    row['opportunity_id'], row['option_id']
                ) != (account, scope, video, at, value['opportunity_id'], value['option_id'])]
                if remaining:
                    conn.execute('UPDATE settings SET value=? WHERE key=?',
                                 (json.dumps(remaining, separators=(',', ':')), playback_bindings.KEY))
                else:
                    conn.execute('DELETE FROM settings WHERE key=?', (playback_bindings.KEY,))


def install(conn, _context):
    root = evidence_ledger.directory(conn)
    if root.is_symlink():
        return
    for kind, path in installed_records(root):
        _convert(conn, root, kind, path)
    old = root / '.retention-retirements'
    current = maintenance_path(root, 1, 'retirements')
    # A current journal supersedes the old one, including reconciled retirements.
    if old.is_symlink() or not old.is_file():
        return
    if current.resolve() != current:
        raise MigrationError('Invalid listening evidence retirement destination')
    if not current.exists():
        fao.write(current, fao.read(old))
    Retirements(root)


def validate(conn):
    if conn.execute("SELECT 1 FROM collection_file_writes WHERE kind='listening-evidence' "
                    "AND selected=1 AND (content_digest IS NULL OR byte_size IS NULL) LIMIT 1").fetchone():
        raise MigrationError('Incomplete listening evidence receipt')


def cleanup(conn):
    root = evidence_ledger.directory(conn)
    if root.is_symlink():
        return
    retired = [path for _, path in installed_records(root)]
    if retired:
        # A duplicate may already have a selected copy. Recount on the next write.
        retired.insert(0, root / '.budget')
    for path in [*retired, root / '.retention-retirements', root / '.retention-inventory']:
        if not path.is_symlink() and path.is_file() and (path.resolve() != path or not fao.delete(path)):
            raise MigrationError(f'Cannot remove busy listening evidence: {path}')
