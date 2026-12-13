"""Replace JSON file-receipt coordinates and inline display manifests with typed columns and preparation files (#2098)."""
import json
import re

from yt_playlist.core.recommendation_content import record_id
from yt_playlist.repos import publication_files
from yt_playlist.repos.schema_inspection import definitions
from yt_playlist.repos.state_document_files import PREPARATION
from ..schema_contract import MigrationError

NAME = 'file_receipt_and_publication_cutover'

_OBJECT = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|TRIGGER|INDEX) ["`]?([^\s("`]+)')

RETIRED_SETTINGS = (
    'home_display_files_id_high_water',
    'listening_output_files_id_high_water',
    'prepared_home_id_high_water',
    'prepared_listening_id_high_water',
    'prepared_report_id_high_water',
)
DROPPED_COLUMNS = ('evidence_maintenance', 'display_manifest')
ADDED_COLUMNS = (
    'receipt_subkind',
    'owner_provider',
    'owner_scope',
    'owner_revision',
    'subject_id',
    'maintenance_pending',
    'maintenance_phase',
    'maintenance_checkpoint_after',
)

OLD_COLLECTION_FILE_WRITES_TABLE = (
    'CREATE TABLE "collection_file_writes" ('
    'id INTEGER PRIMARY KEY AUTOINCREMENT,'
    'kind TEXT,'
    'owner_id TEXT,'
    "content_digest TEXT CHECK(length(content_digest)=64 AND content_digest NOT GLOB '*[^0-9a-f]*'),"
    "byte_size INTEGER CHECK(byte_size IS NULL OR (typeof(byte_size)='integer' AND byte_size BETWEEN 1 AND CASE WHEN kind='playlist-backup' THEN 67108864 WHEN kind='choice-learning' THEN 33558528 WHEN kind='model-run-artifacts' THEN 268435456 ELSE 16777216 END)),"
    "file_status TEXT CHECK(file_status IN ('pending','ready')),"
    'ownership_revision INTEGER,'
    'playlist_id INTEGER,'
    'playlist_account_id INTEGER,'
    'playlist_provider_id TEXT,'
    'playlist_captured_at REAL,'
    'previous_address INTEGER CHECK(previous_address IS NULL OR previous_address>0),'
    'file_address INTEGER AS (coalesce(previous_address,id)) VIRTUAL,'
    "metadata_owner_key TEXT AS (CASE WHEN kind='runtime-metadata' THEN owner_id->>1 END) VIRTUAL,"
    "selected INTEGER NOT NULL DEFAULT 0 CHECK(selected IN (0,1) AND (selected=0 OR (file_status IS 'ready' AND kind IN ('runtime-metadata','listening-evidence')))),"
    'evidence_maintenance TEXT,'
    'display_key TEXT,'
    'display_manifest TEXT CHECK(\n'
    '        (display_key IS NULL AND display_manifest IS NULL) OR\n'
    "        (display_key IS NOT NULL AND display_manifest IS NOT NULL AND file_status='ready'\n"
    "         AND kind IN ('recommendation-output','prepared-display') AND json_type(display_manifest)='object')),"
    'playback_account_id INTEGER,'
    'playback_scope_id TEXT,'
    'playback_video_id TEXT,'
    'playback_at REAL CHECK(\n'
    '        CASE WHEN playback_account_id IS NULL THEN playback_scope_id IS NULL AND playback_video_id IS NULL\n'
    "            AND playback_at IS NULL ELSE COALESCE(kind='listening-evidence' AND owner_id->>0='response'\n"
    "            AND file_status='ready' AND typeof(playback_account_id)='integer'\n"
    '            AND length(playback_scope_id)>0 AND length(playback_video_id)>0\n'
    "            AND typeof(playback_at) IN ('integer','real') AND abs(playback_at)<=1.7976931348623157e308,0) END),"
    "CHECK((id=0 AND typeof(ownership_revision)='integer' AND ownership_revision>=0 AND kind IS NULL\n"
    '       AND owner_id IS NULL AND content_digest IS NULL AND byte_size IS NULL AND file_status IS NULL) OR\n'
    '       (id>0 AND ownership_revision IS NULL AND kind IS NOT NULL AND owner_id IS NOT NULL\n'
    '       AND content_digest IS NOT NULL AND byte_size IS NOT NULL AND file_status IS NOT NULL)),'
    "CHECK((kind IS 'playlist-backup' AND length(owner_id)=32 AND owner_id NOT GLOB '*[^0-9a-f]*'\n"
    '                AND (playlist_id IS NOT NULL OR (playlist_account_id IS NOT NULL AND playlist_provider_id IS NOT NULL AND length(playlist_provider_id)>0)) AND playlist_captured_at IS NOT NULL)\n'
    "            OR (kind IS NOT 'playlist-backup' AND playlist_id IS NULL AND playlist_account_id IS NULL AND playlist_provider_id IS NULL AND playlist_captured_at IS NULL)))"
)

NEW_COLLECTION_FILE_WRITES_TABLE = (
    'CREATE TABLE "collection_file_writes" ('
    'id INTEGER PRIMARY KEY AUTOINCREMENT,'
    'kind TEXT,'
    'owner_id TEXT,'
    'receipt_subkind TEXT,'
    'owner_provider TEXT,'
    'owner_scope TEXT,'
    'owner_revision TEXT,'
    "subject_id INTEGER CHECK(subject_id IS NULL OR (typeof(subject_id)='integer' AND subject_id>0)),"
    "content_digest TEXT CHECK(length(content_digest)=64 AND content_digest NOT GLOB '*[^0-9a-f]*'),"
    "byte_size INTEGER CHECK(byte_size IS NULL OR (typeof(byte_size)='integer' AND byte_size BETWEEN 1 AND CASE WHEN kind='playlist-backup' THEN 67108864 WHEN kind='choice-learning' THEN 33558528 WHEN kind='model-run-artifacts' THEN 268435456 ELSE 16777216 END)),"
    "file_status TEXT CHECK(file_status IN ('pending','ready')),"
    'ownership_revision INTEGER,'
    'playlist_id INTEGER,'
    'playlist_account_id INTEGER,'
    'playlist_provider_id TEXT,'
    'playlist_captured_at REAL,'
    'previous_address INTEGER CHECK(previous_address IS NULL OR previous_address>0),'
    'file_address INTEGER AS (coalesce(previous_address,id)) VIRTUAL,'
    "metadata_owner_key TEXT AS (CASE WHEN kind='runtime-metadata' THEN "
    "CASE WHEN receipt_subkind='alternatives' THEN subject_id||':'||owner_id "
    "WHEN receipt_subkind='native' AND owner_provider IS NOT NULL "
    "THEN length(owner_provider)||':'||owner_provider||':'||length(owner_scope)||':'||owner_scope||':'||owner_id "
    'ELSE owner_id END END) VIRTUAL,'
    "selected INTEGER NOT NULL DEFAULT 0 CHECK(selected IN (0,1) AND (selected=0 OR (file_status IS 'ready' AND kind IN ('runtime-metadata','listening-evidence')))),"
    'maintenance_pending INTEGER CHECK(maintenance_pending IS NULL OR (id=0 AND maintenance_pending IN (0,1))),'
    "maintenance_phase TEXT CHECK(maintenance_phase IS NULL OR (id=0 AND maintenance_phase IN ('inventory','checkpoint','retention'))),"
    "maintenance_checkpoint_after TEXT CHECK(maintenance_checkpoint_after IS NULL OR (id=0 AND typeof(maintenance_checkpoint_after)='text')),"
    "display_key TEXT CHECK(display_key IS NULL OR (length(display_key)>0 AND file_status='ready' AND kind='recommendation-output')),"
    'playback_account_id INTEGER,'
    'playback_scope_id TEXT,'
    'playback_video_id TEXT,'
    'playback_at REAL CHECK(\n'
    '        CASE WHEN playback_account_id IS NULL THEN playback_scope_id IS NULL AND playback_video_id IS NULL\n'
    "            AND playback_at IS NULL ELSE COALESCE(kind='listening-evidence' AND receipt_subkind='response'\n"
    "            AND file_status='ready' AND typeof(playback_account_id)='integer'\n"
    '            AND length(playback_scope_id)>0 AND length(playback_video_id)>0\n'
    "            AND typeof(playback_at) IN ('integer','real') AND abs(playback_at)<=1.7976931348623157e308,0) END),"
    "CHECK((id=0 AND typeof(ownership_revision)='integer' AND ownership_revision>=0 AND kind IS NULL\n"
    '       AND owner_id IS NULL AND receipt_subkind IS NULL AND owner_provider IS NULL AND owner_scope IS NULL\n'
    '       AND owner_revision IS NULL AND subject_id IS NULL AND content_digest IS NULL AND byte_size IS NULL\n'
    '       AND file_status IS NULL AND maintenance_pending IS NOT NULL AND maintenance_phase IS NOT NULL\n'
    '       AND maintenance_checkpoint_after IS NOT NULL) OR\n'
    '       (id>0 AND ownership_revision IS NULL AND kind IS NOT NULL AND owner_id IS NOT NULL\n'
    '       AND content_digest IS NOT NULL AND byte_size IS NOT NULL AND file_status IS NOT NULL\n'
    '       AND maintenance_pending IS NULL AND maintenance_phase IS NULL AND maintenance_checkpoint_after IS NULL)),'
    "CHECK((kind IS 'playlist-backup' AND length(owner_id)=32 AND owner_id NOT GLOB '*[^0-9a-f]*'\n"
    '                AND (playlist_id IS NOT NULL OR (playlist_account_id IS NOT NULL AND playlist_provider_id IS NOT NULL AND length(playlist_provider_id)>0)) AND playlist_captured_at IS NOT NULL)\n'
    "            OR (kind IS NOT 'playlist-backup' AND playlist_id IS NULL AND playlist_account_id IS NULL AND playlist_provider_id IS NULL AND playlist_captured_at IS NULL)))"
)

OLD_PREPARED_DISPLAY_MANIFESTS_VIEW = (
    'CREATE VIEW prepared_display_manifests(key,value) AS\n'
    '        SELECT display_key,display_manifest FROM collection_file_writes WHERE display_key IS NOT NULL'
)

OLD_INDEXES = {
    'ix_collection_metadata_subject': (
        'CREATE INDEX ix_collection_metadata_subject\n'
        "        ON collection_file_writes(owner_id->>0,owner_id->>3) WHERE kind='runtime-metadata'"
    ),
    'ix_collection_selected_evidence': (
        'CREATE UNIQUE INDEX ix_collection_selected_evidence\n'
        "        ON collection_file_writes(owner_id) WHERE kind='listening-evidence' AND selected=1"
    ),
    'ix_collection_selected_metadata': (
        'CREATE UNIQUE INDEX ix_collection_selected_metadata\n'
        '        ON collection_file_writes(metadata_owner_key,owner_id->>0,owner_id->>2)\n'
        "        WHERE kind='runtime-metadata' AND selected=1"
    ),
    'ix_prepared_display_key': (
        'CREATE UNIQUE INDEX ix_prepared_display_key ON collection_file_writes(display_key) WHERE display_key IS NOT NULL'
    ),
    'ix_recommendation_file_identity': (
        "CREATE UNIQUE INDEX ix_recommendation_file_identity ON collection_file_writes(json_extract(owner_id,'$[0]')) WHERE kind='recommendation-output'"
    ),
}

NEW_INDEXES = (
    "CREATE INDEX ix_choice_response_playback_coordinates ON collection_file_writes(playback_account_id,playback_scope_id,playback_video_id,playback_at) WHERE kind='listening-evidence' AND selected=1 AND playback_account_id IS NOT NULL",
    "CREATE INDEX ix_choice_response_playback_window ON collection_file_writes(playback_account_id,playback_at) WHERE kind='listening-evidence' AND selected=1 AND playback_account_id IS NOT NULL",
    'CREATE UNIQUE INDEX ix_collection_file_address ON collection_file_writes(kind,file_address)',
    "CREATE INDEX ix_collection_file_writes_detached_rec ON collection_file_writes(file_address) WHERE kind='recommendation-output' AND file_status='ready' AND display_key IS NULL",
    "CREATE INDEX ix_collection_file_writes_pending ON collection_file_writes(id) WHERE file_status='pending' AND id>0",
    "CREATE INDEX ix_collection_file_writes_unselected_ready ON collection_file_writes(kind, file_address) WHERE selected=0 AND file_status='ready'",
    "CREATE INDEX ix_collection_metadata_subject ON collection_file_writes(receipt_subkind,subject_id) WHERE kind='runtime-metadata'",
    "CREATE UNIQUE INDEX ix_collection_selected_evidence ON collection_file_writes(receipt_subkind,owner_id) WHERE kind='listening-evidence' AND selected=1",
    "CREATE UNIQUE INDEX ix_collection_selected_metadata ON collection_file_writes(metadata_owner_key,receipt_subkind,owner_revision) WHERE kind='runtime-metadata' AND selected=1",
    "CREATE UNIQUE INDEX ix_playlist_backup_capture ON collection_file_writes(owner_id) WHERE kind='playlist-backup'",
    'CREATE INDEX ix_prepared_display_key ON collection_file_writes(display_key) WHERE display_key IS NOT NULL',
    "CREATE UNIQUE INDEX ix_recommendation_file_identity ON collection_file_writes(subject_id) WHERE kind='recommendation-output'",
    'CREATE INDEX ix_state_document_owner ON collection_file_writes(kind,owner_id)',
    "CREATE INDEX ix_vibe_model_file_generation ON collection_file_writes(content_digest,file_status,CAST(owner_id AS INTEGER)) WHERE kind='vibe-model'",
    "CREATE UNIQUE INDEX ix_vibe_model_file_identity ON collection_file_writes(CAST(owner_id AS INTEGER)) WHERE kind='vibe-model'",
)


def predecessor(statements):
    """Restore pre-C379 collection_file_writes DDL, JSON indexes, and prepared_display_manifests view."""
    result = []
    for sql in statements:
        match = _OBJECT.match(sql)
        name = match.group(1) if match else ''
        if name == 'collection_file_writes':
            sql = OLD_COLLECTION_FILE_WRITES_TABLE
        elif name in OLD_INDEXES:
            sql = OLD_INDEXES[name]
        result.append(sql)
    result.append(OLD_PREPARED_DISPLAY_MANIFESTS_VIEW)
    return tuple(result)


def _sequence(conn, table):
    if not conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        return None
    row = conn.execute('SELECT seq FROM sqlite_sequence WHERE name=?', (table,)).fetchone()
    return int(row[0]) if row is not None else None


def _restore_sequence(conn, table, seq):
    if seq is None or seq <= 0:
        return
    if not conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        return
    row = conn.execute('SELECT seq FROM sqlite_sequence WHERE name=?', (table,)).fetchone()
    if row is None:
        conn.execute('INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)', (table, seq))
    elif int(row[0]) < seq:
        conn.execute('UPDATE sqlite_sequence SET seq=? WHERE name=?', (seq, table))


def _parse_maintenance(raw):
    if raw is None or raw == '':
        return 0, 'inventory', ''
    try:
        state = json.loads(raw)
    except ValueError as exc:
        raise MigrationError('Invalid evidence_maintenance JSON on collection_file_writes') from exc
    if not isinstance(state, dict) or set(state) - {'pending', 'phase', 'checkpoint_after'}:
        raise MigrationError('Unexpected evidence_maintenance keys on collection_file_writes')
    pending = state.get('pending', 0)
    if isinstance(pending, bool):
        pending = int(pending)
    elif type(pending) is not int or pending not in (0, 1):
        raise MigrationError('Invalid evidence_maintenance.pending on collection_file_writes')
    phase = state.get('phase', 'inventory')
    if phase not in ('inventory', 'checkpoint', 'retention'):
        raise MigrationError('Invalid evidence_maintenance.phase on collection_file_writes')
    checkpoint_after = state.get('checkpoint_after', '')
    if not isinstance(checkpoint_after, str):
        raise MigrationError('Invalid evidence_maintenance.checkpoint_after on collection_file_writes')
    return pending, phase, checkpoint_after


def _collect_manifests(conn):
    manifests = {}
    max_pub_id = 0
    max_part_id = 0
    for key, raw in conn.execute(
        'SELECT display_key,display_manifest FROM collection_file_writes '
        'WHERE display_key IS NOT NULL ORDER BY id'
    ).fetchall():
        if not any(key.startswith(prefix) for prefix in publication_files.PREFIXES.values()):
            raise MigrationError(f'Unknown display_key prefix on collection_file_writes: {key}')
        try:
            doc = json.loads(raw) if raw is not None else None
        except ValueError as exc:
            raise MigrationError(f'Invalid display_manifest JSON for {key}') from exc
        if not isinstance(doc, dict):
            raise MigrationError(f'Display manifest must be a JSON object for {key}')
        manifests[key] = doc
    for key, raw in conn.execute(
        "SELECT key,value FROM settings WHERE key GLOB 'empty_listening_display:*' ORDER BY key"
    ).fetchall():
        target_key = publication_files.LISTENING + key.removeprefix('empty_listening_display:')
        try:
            doc = json.loads(raw) if raw is not None else None
        except ValueError as exc:
            raise MigrationError(f'Invalid empty_listening_display JSON for {key}') from exc
        if not isinstance(doc, dict):
            raise MigrationError(f'Empty listening display manifest must be a JSON object for {key}')
        manifests.setdefault(target_key, doc)

    for doc in manifests.values():
        pub_id = doc.get('id')
        if type(pub_id) is int and pub_id > max_pub_id:
            max_pub_id = pub_id
        for field in ('files', 'parts'):
            items = doc.get(field)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, list) and item and type(item[0]) is int and item[0] > max_part_id:
                        max_part_id = item[0]

    for setting_key in RETIRED_SETTINGS:
        row = conn.execute('SELECT value FROM settings WHERE key=?', (setting_key,)).fetchone()
        if row is not None and row[0] is not None:
            try:
                val = int(row[0])
            except ValueError as exc:
                raise MigrationError(f'Invalid integer counter in settings.{setting_key}') from exc
            if setting_key.startswith('prepared_'):
                max_pub_id = max(max_pub_id, val)
            else:
                max_part_id = max(max_part_id, val)

    return manifests, max_pub_id, max_part_id


def _validate_pre_cutover_owners(conn):
    bad_meta = conn.execute(
        """
        SELECT id FROM collection_file_writes
        WHERE id>0 AND kind='runtime-metadata' AND NOT (
            json_valid(owner_id) AND json_type(owner_id)='array'
            AND json_array_length(owner_id) IN (3,4)
            AND owner_id->>0 IN ('alternatives','native','choices','conflicts','history')
            AND json_type(owner_id,'$[1]')='text' AND json_valid(owner_id->>1)
            AND json_type(owner_id->>1)='array'
            AND json_array_length(owner_id->>1)=CASE WHEN owner_id->>0='alternatives' THEN 2 ELSE 1 END
            AND json_type(owner_id,'$[2]')='text' AND length(owner_id->>2)>0
            AND (
                (owner_id->>0='alternatives'
                    AND json_type(owner_id->>1,'$[0]')='integer' AND json_extract(owner_id->>1,'$[0]')>0
                    AND json_type(owner_id->>1,'$[1]')='integer' AND json_extract(owner_id->>1,'$[1]')>0)
                OR (owner_id->>0='native'
                    AND ((json_type(owner_id->>1,'$[0]')='text' AND length(json_extract(owner_id->>1,'$[0]'))>0)
                         OR (json_type(owner_id->>1,'$[0]')='integer' AND json_extract(owner_id->>1,'$[0]')>0)))
                OR (owner_id->>0 IN ('choices','conflicts','history')
                    AND typeof(COALESCE(owner_id->>3, json_extract(owner_id->>1,'$[0]')))='integer'
                    AND COALESCE(owner_id->>3, json_extract(owner_id->>1,'$[0]'))>0)
            )
        )
        LIMIT 1
        """
    ).fetchone()
    if bad_meta is not None:
        raise MigrationError(f'Invalid runtime-metadata owner_id JSON on collection_file_writes.id={bad_meta[0]}')

    bad_ev = conn.execute(
        """
        SELECT id FROM collection_file_writes
        WHERE id>0 AND kind='listening-evidence' AND NOT (
            json_valid(owner_id) AND json_type(owner_id)='array' AND json_array_length(owner_id)=2
            AND owner_id->>0 IN ('opportunity','response','forecast','artifact','report','checkpoint')
            AND json_type(owner_id,'$[1]')='text' AND length(owner_id->>1)>0
        )
        LIMIT 1
        """
    ).fetchone()
    if bad_ev is not None:
        raise MigrationError(f'Invalid listening-evidence owner_id JSON on collection_file_writes.id={bad_ev[0]}')

    bad_rec = conn.execute(
        """
        SELECT id FROM collection_file_writes
        WHERE id>0 AND kind='recommendation-output' AND NOT (
            json_valid(owner_id) AND json_type(owner_id)='array' AND json_array_length(owner_id)=4
            AND json_type(owner_id,'$[0]')='integer' AND (owner_id->>0)>0
            AND json_type(owner_id,'$[1]')='text' AND length(owner_id->>1)>0
            AND json_type(owner_id,'$[2]')='text' AND length(owner_id->>2)>0
            AND json_type(owner_id,'$[3]')='text'
        )
        LIMIT 1
        """
    ).fetchone()
    if bad_rec is not None:
        raise MigrationError(f'Invalid recommendation-output owner_id JSON on collection_file_writes.id={bad_rec[0]}')


def _stamp_migrated_manifest(conn, key, doc):
    prefix = next(prefix for prefix in publication_files.PREFIXES.values() if key.startswith(prefix))
    owner, parts = publication_files._manifest_parts(prefix, doc)
    for surface, chunk, filename, digest, size in parts:
        identity = record_id(filename)
        if identity is None:
            continue
        conn.execute(
            "UPDATE collection_file_writes SET display_key=? "
            "WHERE kind='recommendation-output' AND subject_id=? AND file_status='ready' "
            'AND receipt_subkind=? AND owner_id=? AND owner_revision=? '
            'AND content_digest=? AND byte_size=?',
            (key, identity, owner, surface, chunk, digest, size),
        )


def install(conn, _context):
    row0 = conn.execute(
        'SELECT ownership_revision,evidence_maintenance FROM collection_file_writes WHERE id=0'
    ).fetchone()
    maintenance = _parse_maintenance(row0[1]) if row0 is not None else None
    manifests, max_pub_id, max_part_id = _collect_manifests(conn)
    _validate_pre_cutover_owners(conn)

    old_seq = _sequence(conn, 'collection_file_writes')
    max_existing_id = conn.execute('SELECT COALESCE(MAX(id), 0) FROM collection_file_writes').fetchone()[0]

    conn.execute('DROP VIEW IF EXISTS prepared_display_manifests')
    conn.execute(
        NEW_COLLECTION_FILE_WRITES_TABLE.replace(
            'CREATE TABLE "collection_file_writes" (',
            'CREATE TABLE "collection_file_writes__new" (',
            1,
        )
    )
    if row0 is not None:
        conn.execute(
            'INSERT INTO collection_file_writes__new('
            'id,ownership_revision,selected,maintenance_pending,maintenance_phase,maintenance_checkpoint_after'
            ') VALUES (0,?,0,?,?,?)',
            (row0[0], *maintenance),
        )

    native_raw = "json_extract(owner_id->>1,'$[0]')"
    is_native_triple = (
        f"(owner_id->>0='native' AND typeof({native_raw})='text' AND substr({native_raw},1,1)='[' "
        f"AND json_valid({native_raw}) AND json_type({native_raw})='array' "
        f"AND json_array_length({native_raw})=3 "
        f"AND json_type({native_raw},'$[0]')='text' AND length(({native_raw})->>0)>0 "
        f"AND json_type({native_raw},'$[1]')='text' AND length(({native_raw})->>1)>0 "
        f"AND json_type({native_raw},'$[2]')='text' AND length(({native_raw})->>2)>0)"
    )

    conn.execute(
        f"""
        INSERT INTO collection_file_writes__new(
            id, kind, owner_id, receipt_subkind, owner_provider, owner_scope, owner_revision, subject_id,
            content_digest, byte_size, file_status, ownership_revision,
            playlist_id, playlist_account_id, playlist_provider_id, playlist_captured_at,
            previous_address, selected, display_key,
            playback_account_id, playback_scope_id, playback_video_id, playback_at
        )
        SELECT
            id,
            kind,
            CASE
                WHEN kind='runtime-metadata' THEN
                    CASE
                        WHEN owner_id->>0='alternatives' THEN CAST(json_extract(owner_id->>1,'$[1]') AS TEXT)
                        WHEN {is_native_triple} THEN ({native_raw})->>2
                        WHEN owner_id->>0='native' THEN CAST({native_raw} AS TEXT)
                        ELSE CAST(COALESCE(owner_id->>3, json_extract(owner_id->>1,'$[0]')) AS TEXT)
                    END
                WHEN kind='listening-evidence' THEN CAST(owner_id->>1 AS TEXT)
                WHEN kind='recommendation-output' THEN CAST(owner_id->>2 AS TEXT)
                ELSE owner_id
            END,
            CASE
                WHEN kind IN ('runtime-metadata','listening-evidence') THEN CAST(owner_id->>0 AS TEXT)
                WHEN kind='recommendation-output' THEN CAST(owner_id->>1 AS TEXT)
                ELSE NULL
            END,
            CASE
                WHEN kind='runtime-metadata' AND {is_native_triple} THEN ({native_raw})->>0
                ELSE NULL
            END,
            CASE
                WHEN kind='runtime-metadata' AND {is_native_triple} THEN ({native_raw})->>1
                ELSE NULL
            END,
            CASE
                WHEN kind='runtime-metadata' THEN CAST(owner_id->>2 AS TEXT)
                WHEN kind='recommendation-output' THEN CAST(owner_id->>3 AS TEXT)
                ELSE NULL
            END,
            CASE
                WHEN kind='runtime-metadata' THEN
                    CASE
                        WHEN owner_id->>0='alternatives' THEN CAST(json_extract(owner_id->>1,'$[0]') AS INTEGER)
                        WHEN owner_id->>0='native' THEN NULL
                        ELSE CAST(COALESCE(owner_id->>3, json_extract(owner_id->>1,'$[0]')) AS INTEGER)
                    END
                WHEN kind='recommendation-output' THEN CAST(owner_id->>0 AS INTEGER)
                ELSE NULL
            END,
            content_digest,
            byte_size,
            file_status,
            ownership_revision,
            playlist_id,
            playlist_account_id,
            playlist_provider_id,
            playlist_captured_at,
            previous_address,
            selected,
            NULL,
            playback_account_id,
            playback_scope_id,
            playback_video_id,
            playback_at
        FROM collection_file_writes
        WHERE id > 0
        """
    )

    conn.execute('DROP TABLE collection_file_writes')
    conn.execute('ALTER TABLE collection_file_writes__new RENAME TO collection_file_writes')
    for sql in NEW_INDEXES:
        conn.execute(sql)

    target_seq = max(
        old_seq or 0,
        int(max_existing_id),
        int(max_pub_id),
        (int(max_part_id) // publication_files.PART_STRIDE + 1) if max_part_id > 0 else 0,
    )
    _restore_sequence(conn, 'collection_file_writes', target_seq)

    ordered_keys = sorted(
        manifests,
        key=lambda k: (k == 'prepared_listening:current', k),
    )
    for key in ordered_keys:
        doc = manifests[key]
        PREPARATION.write(conn, key, doc)
        if PREPARATION.read(conn, key) != doc:
            raise MigrationError(f'Prepared display conversion was incomplete for {key}')
        _stamp_migrated_manifest(conn, key, doc)

    conn.execute("DELETE FROM settings WHERE key GLOB 'empty_listening_display:*'")
    conn.execute(
        'DELETE FROM settings WHERE key IN (?,?,?,?,?)',
        RETIRED_SETTINGS,
    )

    if conn.execute('PRAGMA foreign_key_check').fetchone():
        raise MigrationError('Rebuilding collection_file_writes left an invalid foreign key')


def validate(conn):
    if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='prepared_display_manifests'").fetchone():
        raise MigrationError('Retired prepared_display_manifests view remains')
    cols = {row[1] for row in conn.execute('PRAGMA main.table_xinfo(collection_file_writes)')}
    for col in DROPPED_COLUMNS:
        if col in cols:
            raise MigrationError(f'Retired column remains on collection_file_writes: {col}')
    for col in ADDED_COLUMNS:
        if col not in cols:
            raise MigrationError(f'Required column missing on collection_file_writes: {col}')
    if conn.execute("SELECT 1 FROM settings WHERE key GLOB 'empty_listening_display:*' LIMIT 1").fetchone():
        raise MigrationError('Retired empty_listening_display setting remains')
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?,?,?,?) LIMIT 1', RETIRED_SETTINGS).fetchone():
        raise MigrationError('Retired publication sequence setting remains')
    table_sql = definitions(conn, ('collection_file_writes',)).get('collection_file_writes', '')
    if 'json_' in table_sql or '->>' in table_sql:
        raise MigrationError('JSON expression remains in collection_file_writes table definition')
    for name, idx_sql in conn.execute(
        "SELECT name,sql FROM main.sqlite_schema WHERE type='index' AND tbl_name='collection_file_writes' AND sql IS NOT NULL"
    ):
        if 'json_' in idx_sql or '->>' in idx_sql:
            raise MigrationError(f'JSON expression remains in collection_file_writes index {name}')
