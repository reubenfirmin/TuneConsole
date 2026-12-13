"""Exact file coordinates retained on Home, listening, and report publications."""
import json

from yt_playlist.core.recommendation_content import FILE_IDENTITY, FILE_KIND, record_id
from yt_playlist.core.sql import in_placeholders
from yt_playlist.repos import worker_settings
from yt_playlist.repos.state_document_files import PREPARATION

OWNERS = {
    'home_display_files': 'home_display_publications',
    'listening_output_files': 'listening_output_publications',
}
HOME = 'prepared_home:'
LISTENING = 'prepared_listening:'
REPORT = 'prepared_report:'
REPORT_TABLE = 'recommendation_report_publications'
PREFIXES = {
    'home_display_publications': HOME,
    'listening_output_publications': LISTENING,
    REPORT_TABLE: REPORT,
}
INDEX = 'ix_prepared_display_key'
RECEIPTS = 'collection_file_writes'
MANIFESTS = 'prepared_display_manifests'
PART_STRIDE = 8192
_LISTENING_CURRENT = LISTENING + 'current'
_LISTENING_PREVIOUS = LISTENING + 'previous'


def _has_manifest_view(conn):
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='view' AND name=?",
            (MANIFESTS,),
        ).fetchone()
        is not None
    )


def next_identity(conn, _prefix=None):
    has_seq_table = (
        conn.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone()
        is not None
    )
    row = (
        conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='collection_file_writes'"
        ).fetchone()
        if has_seq_table
        else None
    )
    max_id = conn.execute('SELECT COALESCE(MAX(id), 0) FROM collection_file_writes').fetchone()[0]
    identity = max(int(row[0]) if row is not None else 0, int(max_id)) + 1
    if has_seq_table:
        if row is None:
            conn.execute(
                "INSERT INTO sqlite_sequence(name, seq) VALUES ('collection_file_writes', ?)",
                (identity,),
            )
        else:
            conn.execute(
                "UPDATE sqlite_sequence SET seq=? WHERE name='collection_file_writes'",
                (identity,),
            )
    return identity


def numbered_parts(identity, descriptors):
    base = int(identity) * PART_STRIDE
    return [[base + position, *descriptor] for position, descriptor in enumerate(descriptors)]


def _manifest_parts(prefix, value):
    if prefix == REPORT:
        parts = [
            (value['surface'], str(position), *part[1:4])
            for position, part in enumerate(value.get('parts') or ())
            if part is not None
        ]
        return 'recommendation_report_files', parts
    owner = 'home_display_files' if prefix == HOME else 'listening_output_files'
    parts = [tuple(part[1:6]) for part in (value.get('files') or ())]
    return owner, parts


def _stamp_receipts(conn, key, prefix, value, *, allow_existing_keys=()):
    owner, parts = _manifest_parts(prefix, value)
    allowed = (key, *allow_existing_keys)
    marks = in_placeholders(allowed)
    matched = 0
    for surface, chunk, filename, digest, size in parts:
        identity = record_id(filename)
        if identity is None:
            continue
        matched += conn.execute(
            f'UPDATE {RECEIPTS} SET display_key=? '
            f"WHERE kind='{FILE_KIND}' AND {FILE_IDENTITY}=? "
            f"AND (display_key IS NULL OR display_key IN ({marks})) AND file_status='ready' "
            'AND receipt_subkind=? AND owner_id=? AND owner_revision=? '
            'AND content_digest=? AND byte_size=?',
            (key, identity, *allowed, owner, surface, chunk, digest, size),
        ).rowcount
    return parts, matched


def clear(conn, key):
    conn.execute(f'UPDATE {RECEIPTS} SET display_key=NULL WHERE display_key=?', (key,))
    PREPARATION.clear(conn, key)
    if key in (_LISTENING_CURRENT, _LISTENING_PREVIOUS):
        sibling = _LISTENING_PREVIOUS if key == _LISTENING_CURRENT else _LISTENING_CURRENT
        sibling_doc = PREPARATION.read(conn, sibling)
        if isinstance(sibling_doc, dict):
            _stamp_receipts(conn, sibling, LISTENING, sibling_doc)


def move_listening(conn, source, destination):
    source_doc = PREPARATION.read(conn, source)
    conn.execute(f'UPDATE {RECEIPTS} SET display_key=NULL WHERE display_key=?', (destination,))
    PREPARATION.clear(conn, destination)
    conn.execute(
        f'UPDATE {RECEIPTS} SET display_key=? WHERE display_key=?',
        (destination, source),
    )
    if source_doc is not None:
        PREPARATION.write(conn, destination, source_doc)
        PREPARATION.clear(conn, source)


def save(conn, key, value):
    prefix = next(prefix for prefix in PREFIXES.values() if key.startswith(prefix))
    conn.execute(f'UPDATE {RECEIPTS} SET display_key=NULL WHERE display_key=?', (key,))
    allow_existing = (_LISTENING_CURRENT, _LISTENING_PREVIOUS) if prefix == LISTENING else ()
    parts, matched = _stamp_receipts(
        conn, key, prefix, value, allow_existing_keys=allow_existing
    )
    if parts and not matched:
        raise ValueError('Prepared display requires a completed file receipt')
    if not parts and prefix != LISTENING:
        raise ValueError('Prepared display requires at least one file')
    PREPARATION.write(conn, key, value)
    if key == _LISTENING_PREVIOUS:
        current_doc = PREPARATION.read(conn, _LISTENING_CURRENT)
        if isinstance(current_doc, dict):
            _stamp_receipts(
                conn,
                _LISTENING_CURRENT,
                LISTENING,
                current_doc,
                allow_existing_keys=(_LISTENING_PREVIOUS,),
            )


def document(conn, key):
    doc = PREPARATION.read(conn, key)
    return doc if isinstance(doc, dict) else None


def fields(conn, key, *field_names):
    doc = document(conn, key)
    if doc is None:
        return None
    result = []
    for name in field_names:
        val = doc.get(name)
        if isinstance(val, (list, dict)):
            val = json.dumps(val, separators=(',', ':'))
        result.append(val)
    return tuple(result)


def listening_reference(conn, keys, surface, chunk_key):
    for name in sorted(keys):
        doc = document(conn, name)
        if not doc:
            continue
        for row in doc.get('files') or ():
            if isinstance(row, list) and len(row) >= 6 and row[1] == surface and row[2] == chunk_key:
                return (row[3], row[4], row[5])
    return None


def installed_table(conn, table):
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


def installed_manifests(conn):
    return (
        conn.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (INDEX,)).fetchone()
        is not None
    )


def references(conn, table):
    if not installed_table(conn, table):
        if _has_manifest_view(conn) or not PREPARATION.available(conn):
            relation = MANIFESTS if _has_manifest_view(conn) else 'settings'
            return _legacy_manifest_references(conn, PREFIXES[table], relation=relation)
        return manifest_references(conn, PREFIXES[table])
    return conn.execute(
        'SELECT f.value->>0,f.value->>1,f.value->>2,f.value->>3,f.value->>4,f.value->>5 '
        f'FROM {table} p,json_each(p.files) f ORDER BY f.value->>0'
    )


def _legacy_manifest_references(conn, prefix, *, relation=MANIFESTS):
    if prefix == REPORT:
        keys = "f.value->>0,p.value->>'surface',CAST(f.key AS TEXT),f.value->>1,f.value->>2,f.value->>3"
        field = 'parts'
    else:
        keys = 'f.value->>0,f.value->>1,f.value->>2,f.value->>3,f.value->>4,f.value->>5'
        field = 'files'
    return conn.execute(
        f"SELECT {keys} FROM {relation} p,json_each(p.value,'$.{field}') f "
        "WHERE p.key GLOB ? AND f.type='array' ORDER BY f.value->>0",
        (prefix + '*',),
    )


def manifest_references(conn, prefix):
    rows = []
    for _name, doc in PREPARATION.entries(conn, prefix):
        if not isinstance(doc, dict):
            continue
        if prefix == REPORT:
            surface = doc.get('surface')
            for position, part in enumerate(doc.get('parts') or ()):
                if isinstance(part, list) and len(part) >= 4:
                    rows.append((part[0], surface, str(position), part[1], part[2], part[3]))
        else:
            for part in doc.get('files') or ():
                if isinstance(part, list) and len(part) >= 6:
                    rows.append((part[0], part[1], part[2], part[3], part[4], part[5]))
    rows.sort(key=lambda item: item[0])
    return rows


def protected(conn, table, names):
    if not installed_table(conn, table):
        if _has_manifest_view(conn) or not PREPARATION.available(conn):
            relation = MANIFESTS if _has_manifest_view(conn) else 'settings'
            return _legacy_protected_parts(conn, PREFIXES[table], names, relation=relation)
        return protected_parts(conn, PREFIXES[table], names)
    markers = in_placeholders(names)
    return {
        name
        for name, in conn.execute(
            f'SELECT DISTINCT f.value->>3 FROM {table} p,json_each(p.files) f '
            f'WHERE f.value->>3 IN ({markers})',
            names,
        )
    }


def _legacy_protected_parts(conn, prefix, names, *, relation=MANIFESTS):
    field, position = ('parts', 1) if prefix == REPORT else ('files', 3)
    return {
        name
        for name, in conn.execute(
            f"SELECT f.value->>{position} FROM {relation} p,json_each(p.value,'$.{field}') f "
            f"WHERE p.key GLOB ? AND f.type='array' AND f.value->>{position} IN ({in_placeholders(names)})",
            (prefix + '*', *names),
        )
    }


def protected_parts(conn, prefix, names):
    if _has_manifest_view(conn):
        return _legacy_protected_parts(conn, prefix, names)
    field, position = ('parts', 1) if prefix == REPORT else ('files', 3)
    wanted = set(names)
    if not wanted or not PREPARATION.available(conn):
        return set()
    found = set()
    for _name, doc in PREPARATION.entries(conn, prefix):
        if not isinstance(doc, dict):
            continue
        for part in doc.get(field) or ():
            if isinstance(part, list) and len(part) > position and part[position] in wanted:
                found.add(part[position])
    return found


def relocate(conn, table, replacements):
    if not installed_table(conn, table):
        prefix = PREFIXES[table]
        field, position = ('parts', 1) if prefix == REPORT else ('files', 3)
        if _has_manifest_view(conn) or not PREPARATION.available(conn):
            current = _has_manifest_view(conn)
            relation = MANIFESTS if current else 'settings'
            for key, raw in conn.execute(
                f'SELECT key,value FROM {relation} WHERE key GLOB ?', (prefix + '*',)
            ).fetchall():
                manifest = json.loads(raw)
                if _replace_filenames(manifest[field], replacements, position):
                    encoded = json.dumps(manifest, separators=(',', ':'))
                    if current:
                        conn.execute(
                            f'UPDATE {RECEIPTS} SET display_manifest=? WHERE display_key=?',
                            (encoded, key),
                        )
                    else:
                        worker_settings.save(conn, key, encoded)
            return
        for name, manifest in PREPARATION.entries(conn, prefix):
            if isinstance(manifest, dict) and _replace_filenames(
                manifest.get(field) or [], replacements, position
            ):
                PREPARATION.write(conn, name, manifest)
        return
    if table == REPORT_TABLE:
        for identity, filename in replacements.items():
            conn.execute(
                'UPDATE recommendation_report_parts SET filename=? WHERE id=?',
                (filename, identity),
            )
        return
    for identity, encoded in conn.execute(f'SELECT id,files FROM {table}').fetchall():
        rows = json.loads(encoded)
        if _replace_filenames(rows, replacements, 3):
            conn.execute(
                f'UPDATE {table} SET files=? WHERE id=?', (json.dumps(rows), identity)
            )


def _replace_filenames(rows, replacements, position):
    changed = False
    for row in rows:
        if row is not None and row[0] in replacements and row[position] != replacements[row[0]]:
            row[position] = replacements[row[0]]
            changed = True
    return changed
