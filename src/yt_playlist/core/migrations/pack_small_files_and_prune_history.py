"""Add packed-container coordinates on file receipts and prune dead history (issues 2624 and 2627)."""
from yt_playlist.core.sql import in_placeholders
from yt_playlist.repos import credit_retention, individual_rankings, metadata_history
from yt_playlist.repos.managed_file_retention import (
    RECEIPT_RETENTION_SECONDS,
    TELEMETRY_RETENTION_SECONDS,
    _PRUNABLE_RAW_TELEMETRY_KINDS,
)
from yt_playlist.repos.schema_inspection import definitions
from ..schema_contract import MigrationError

NAME = 'pack_small_files_and_prune_history'
ADDED_COLUMNS = (
    ('pack_file_id', "INTEGER CHECK(pack_file_id IS NULL OR (typeof(pack_file_id)='integer' AND pack_file_id>0))"),
    ('pack_offset', "INTEGER CHECK(pack_offset IS NULL OR (typeof(pack_offset)='integer' AND pack_offset>=0))"),
    ('pack_length', "INTEGER CHECK(pack_length IS NULL OR (typeof(pack_length)='integer' AND pack_length>0))"),
)
ADDED_INDEX = 'ix_collection_pack_file'


def predecessor(statements):
    updated = []
    for sql in statements:
        if sql.startswith(f'CREATE INDEX {ADDED_INDEX} '):
            continue
        if sql.startswith('CREATE TABLE "collection_file_writes" ('):
            for col_name, col_def in ADDED_COLUMNS:
                sql = sql.replace(f', {col_name} {col_def}', '', 1)
        updated.append(sql)
    return tuple(updated)


def install(conn, context):
    cols = {row[1] for row in conn.execute('PRAGMA main.table_xinfo(collection_file_writes)')}
    for col_name, col_def in ADDED_COLUMNS:
        if col_name not in cols:
            conn.execute(f'ALTER TABLE collection_file_writes ADD COLUMN {col_name} {col_def}')
    conn.execute(
        f'CREATE INDEX IF NOT EXISTS {ADDED_INDEX} '
        'ON collection_file_writes(kind, pack_file_id) WHERE pack_file_id IS NOT NULL'
    )

    now = float(context.now)
    while credit_retention.step(conn, now):
        pass
    after = 0
    while True:
        _removed, after = metadata_history.prune_routine_selections(conn, after_id=after, limit=4096)
        if not after:
            break
    individual_rankings.prune_pools(conn)
    marks = in_placeholders(_PRUNABLE_RAW_TELEMETRY_KINDS)
    conn.execute(
        f'DELETE FROM player_events WHERE kind IN ({marks}) AND at<?',
        (*_PRUNABLE_RAW_TELEMETRY_KINDS, now - TELEMETRY_RETENTION_SECONDS),
    )
    conn.execute(
        'DELETE FROM playback_feedback_receipts WHERE observed_at<?',
        (now - RECEIPT_RETENTION_SECONDS,),
    )


def validate(conn):
    cols = {row[1] for row in conn.execute('PRAGMA main.table_xinfo(collection_file_writes)')}
    for col_name, _ in ADDED_COLUMNS:
        if col_name not in cols:
            raise MigrationError(f'Missing packed receipt column {col_name} on collection_file_writes')
    if ADDED_INDEX not in definitions(conn, (ADDED_INDEX,)):
        raise MigrationError(f'Missing index {ADDED_INDEX} on collection_file_writes')
    invalid = conn.execute(
        'SELECT 1 FROM collection_file_writes WHERE '
        '((pack_file_id IS NULL) <> (pack_offset IS NULL)) '
        'OR ((pack_file_id IS NULL) <> (pack_length IS NULL)) '
        'OR (id=0 AND pack_file_id IS NOT NULL) LIMIT 1'
    ).fetchone()
    if invalid:
        raise MigrationError('Invalid packed receipt coordinates on collection_file_writes')
