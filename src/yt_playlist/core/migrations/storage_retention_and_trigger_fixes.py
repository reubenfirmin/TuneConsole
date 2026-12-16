"""Add retention indexes and skip device-generated playlists in evidence triggers."""
import re

from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'storage_retention_and_trigger_fixes'

_OBJECT = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|TRIGGER|INDEX) ["`]?([^\s("`]+)')

ADDED_INDEXES = (
    'ix_recording_embedding_files_publication',
    'ix_artist_embedding_files_publication',
    'ix_recordings_musical_profile_publication',
    'ix_rec_musical_sources_musical_profile_publication',
    'ix_collection_file_writes_pending',
    'ix_collection_file_writes_unselected_ready',
    'ix_collection_file_writes_detached_rec',
)

_PREVIOUS_TRIGGERS = {
    'rec_capture_playlist_items_delete': (
        "CREATE TRIGGER rec_capture_playlist_items_delete AFTER DELETE ON playlist_items "
        "BEGIN UPDATE settings SET value=CAST(value AS INTEGER)+1 "
        "WHERE key IN ('recommendation_refresh_revision','recommendation_evidence_revision'); END"
    ),
    'rec_capture_playlist_items_insert': (
        "CREATE TRIGGER rec_capture_playlist_items_insert AFTER INSERT ON playlist_items "
        "BEGIN UPDATE settings SET value=CAST(value AS INTEGER)+1 "
        "WHERE key IN ('recommendation_refresh_revision','recommendation_evidence_revision'); END"
    ),
    'rec_capture_playlist_items_update': (
        "CREATE TRIGGER rec_capture_playlist_items_update AFTER UPDATE ON playlist_items "
        "WHEN OLD.playlist_id IS NOT NEW.playlist_id OR OLD.track_source_id IS NOT NEW.track_source_id "
        "BEGIN UPDATE settings SET value=CAST(value AS INTEGER)+1 "
        "WHERE key IN ('recommendation_refresh_revision','recommendation_evidence_revision'); END"
    ),
}

UPDATED_TRIGGERS = {
    'rec_capture_playlist_items_delete': (
        "CREATE TRIGGER rec_capture_playlist_items_delete AFTER DELETE ON playlist_items "
        "WHEN NOT EXISTS (SELECT 1 FROM playlists WHERE id=OLD.playlist_id AND device_generated=1) "
        "BEGIN UPDATE settings SET value=CAST(value AS INTEGER)+1 "
        "WHERE key IN ('recommendation_refresh_revision','recommendation_evidence_revision'); END"
    ),
    'rec_capture_playlist_items_insert': (
        "CREATE TRIGGER rec_capture_playlist_items_insert AFTER INSERT ON playlist_items "
        "WHEN NOT EXISTS (SELECT 1 FROM playlists WHERE id=NEW.playlist_id AND device_generated=1) "
        "BEGIN UPDATE settings SET value=CAST(value AS INTEGER)+1 "
        "WHERE key IN ('recommendation_refresh_revision','recommendation_evidence_revision'); END"
    ),
    'rec_capture_playlist_items_update': (
        "CREATE TRIGGER rec_capture_playlist_items_update AFTER UPDATE ON playlist_items "
        "WHEN (OLD.playlist_id IS NOT NEW.playlist_id OR OLD.track_source_id IS NOT NEW.track_source_id) "
        "AND (NOT EXISTS (SELECT 1 FROM playlists WHERE id=NEW.playlist_id AND device_generated=1) "
        "OR NOT EXISTS (SELECT 1 FROM playlists WHERE id=OLD.playlist_id AND device_generated=1)) "
        "BEGIN UPDATE settings SET value=CAST(value AS INTEGER)+1 "
        "WHERE key IN ('recommendation_refresh_revision','recommendation_evidence_revision'); END"
    ),
}


def predecessor(statements):
    """Restore pre-C301 playlist_items triggers and omit new indexes when validating older DBs."""
    added = set(ADDED_INDEXES)
    result = []
    for sql in statements:
        match = _OBJECT.match(sql)
        name = match.group(1) if match else None
        if name in added:
            continue
        if name in _PREVIOUS_TRIGGERS:
            result.append(_PREVIOUS_TRIGGERS[name])
        else:
            result.append(sql)
    return tuple(result)


def install(conn, _context):
    conn.execute(
        'CREATE INDEX IF NOT EXISTS ix_recording_embedding_files_publication '
        'ON recording_embedding_files(publication) WHERE file_id IS NULL'
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS ix_artist_embedding_files_publication '
        'ON artist_embedding_files(publication) WHERE file_id IS NULL'
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS ix_recordings_musical_profile_publication '
        'ON recordings(musical_profile_publication) '
        'WHERE musical_profile_file_id IS NULL AND musical_profile_publication IS NOT NULL'
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS ix_rec_musical_sources_musical_profile_publication '
        'ON rec_musical_sources(musical_profile_publication) '
        'WHERE musical_profile_file_id IS NULL AND musical_profile_publication IS NOT NULL'
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS ix_collection_file_writes_pending '
        "ON collection_file_writes(id) WHERE file_status='pending' AND id>0"
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS ix_collection_file_writes_unselected_ready '
        "ON collection_file_writes(kind, file_address) WHERE selected=0 AND file_status='ready'"
    )
    conn.execute(
        'CREATE INDEX IF NOT EXISTS ix_collection_file_writes_detached_rec '
        "ON collection_file_writes(file_address) "
        "WHERE kind='recommendation-output' AND file_status='ready' "
        'AND chunk_id IS NULL AND display_key IS NULL'
    )
    for name, sql in UPDATED_TRIGGERS.items():
        conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
        conn.execute(sql)


def validate(conn):
    from . import managed_layout, metadata_file_layout
    required = set(ADDED_INDEXES)
    if conn.execute('SELECT 1 FROM schema_changes WHERE name=?', (managed_layout.NAME,)).fetchone():
        required.difference_update(metadata_file_layout.INDEXES)
    if required != definitions(conn, required).keys():
        raise MigrationError('Required storage retention index is missing')
    if conn.execute('SELECT 1 FROM schema_changes WHERE name=?',
                    ('remove_recommendation_input_triggers',)).fetchone():
        return
    rows = dict(conn.execute(
        "SELECT name, sql FROM sqlite_schema WHERE type='trigger' AND name IN ("
        "'rec_capture_playlist_items_delete','rec_capture_playlist_items_insert',"
        "'rec_capture_playlist_items_update')"
    ).fetchall())
    for name in UPDATED_TRIGGERS:
        if name not in rows or 'device_generated=1' not in (rows[name] or ''):
            raise MigrationError('Updated playlist_items evidence trigger is missing: ' + name)
