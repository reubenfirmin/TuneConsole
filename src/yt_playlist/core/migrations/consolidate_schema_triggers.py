"""Consolidate redundant SQLite triggers across hot write tables."""
import re

from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'consolidate_schema_triggers'

_OBJECT = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|TRIGGER|INDEX) ["`]?([^\s("`]+)')

_BOTH_REVISIONS = (
    "BEGIN UPDATE settings SET value=CAST(value AS INTEGER)+1 "
    "WHERE key IN ('recommendation_refresh_revision','recommendation_evidence_revision'); END"
)

_SINGLE_REFRESH = (
    "BEGIN UPDATE settings SET value=CAST(value AS INTEGER)+1 "
    "WHERE key='recommendation_refresh_revision'; END"
)

_DUAL_REFRESH = (
    "BEGIN UPDATE settings SET value=CAST(value AS INTEGER)+1 "
    "WHERE key='recommendation_refresh_revision'; "
    "UPDATE settings SET value=CAST(value AS INTEGER)+1 "
    "WHERE key='recommendation_evidence_revision'; END"
)

PAIRED_REC_CAPTURE_TRIGGERS = (
    'rec_capture_account_albums_delete',
    'rec_capture_account_albums_insert',
    'rec_capture_account_albums_update',
    'rec_capture_album_unattributed',
    'rec_capture_entry_artists_delete',
    'rec_capture_entry_artists_insert',
    'rec_capture_entry_artists_update',
    'rec_capture_listening_observations_delete',
    'rec_capture_listening_observations_insert',
    'rec_capture_listening_observations_update',
    'rec_capture_play_events_delete',
    'rec_capture_play_events_insert',
    'rec_capture_play_events_update',
    'rec_capture_playlist_items_delete',
    'rec_capture_playlist_items_insert',
    'rec_capture_playlist_items_update',
    'rec_capture_playlist_scope_preferences_delete',
    'rec_capture_playlist_scope_preferences_insert',
    'rec_capture_playlist_scope_preferences_update',
    'rec_capture_playlists_delete',
    'rec_capture_playlists_insert',
    'rec_capture_playlists_update',
    'rec_capture_rec_feedback_delete',
    'rec_capture_rec_feedback_insert',
    'rec_capture_rec_feedback_update',
)

DROPPED_TRIGGERS = (
    # Legacy track_sources table-split duplicates
    'rec_capture_youtube_items_delete',
    'rec_capture_youtube_items_insert',
    'rec_capture_youtube_items_update',
    'rec_content_youtube_items_delete',
    'rec_content_youtube_items_insert',
    'rec_content_youtube_items_update',
    'rec_content_unresolved_items_delete',
    'rec_content_unresolved_items_insert',
    'rec_content_unresolved_items_update',
    # Duplicate recommendation_evidence_revision mirrors
    *(name.replace('rec_capture_', 'rec_evidence_', 1) for name in PAIRED_REC_CAPTURE_TRIGGERS),
    # Redundant collection_recovery_changed_* per-column/per-key triggers
    'collection_recovery_changed_model_settings_delete',
    'collection_recovery_changed_model_settings_insert',
    'collection_recovery_changed_model_settings_update',
    'collection_recovery_changed_spotify_settings_delete',
    'collection_recovery_changed_spotify_settings_insert',
    'collection_recovery_changed_spotify_settings_update',
    'collection_recovery_changed_sync_settings_delete',
    'collection_recovery_changed_sync_settings_insert',
    'collection_recovery_changed_sync_settings_update',
    'collection_recovery_changed_taste_settings_delete',
    'collection_recovery_changed_taste_settings_insert',
    'collection_recovery_changed_taste_settings_update',
    'collection_recovery_changed_action_backup_inventory_delete',
    'collection_recovery_changed_action_backup_inventory_insert',
    'collection_recovery_changed_action_backup_inventory_key',
    'collection_recovery_changed_action_backup_inventory_update',
    'collection_recovery_changed_actions_key',
    'collection_recovery_changed_playlist_canvas_delete',
    'collection_recovery_changed_playlist_canvas_insert',
    'collection_recovery_changed_playlist_canvas_key',
    'collection_recovery_changed_playlist_canvas_update',
    'collection_recovery_changed_playlist_recipe_delete',
    'collection_recovery_changed_playlist_recipe_insert',
    'collection_recovery_changed_playlist_recipe_key',
    'collection_recovery_changed_playlist_recipe_update',
    'collection_recovery_changed_action_steps_key',
    'collection_recovery_changed_artists_key',
    'collection_recovery_changed_radio_sessions_key',
    'collection_recovery_changed_road_trip_recipes_key',
    # Redundant settings retired-key guards
    'retired_workflow_settings_insert',
    'retired_workflow_settings_update',
    'saved_recommendation_settings_insert',
    'saved_recommendation_settings_update',
    'spotify_import_settings_insert',
    'spotify_import_settings_update',
    'taste_control_settings_insert',
    'taste_control_settings_update',
    # Redundant collection_file_writes contract guards
    'valid_recommendation_file_receipt_insert',
    'valid_recommendation_file_receipt_update',
    'valid_vibe_model_file_identity_insert',
    'valid_vibe_model_file_identity_update',
)

_RECOVERY_BUMP = 'BEGIN UPDATE collection_file_writes SET ownership_revision=ownership_revision+1 WHERE id=0; END'


def _settings_recovery(row):
    return (
        f"CASE WHEN {row}.key IN ('recording_model_state','artist_model_state') "
        f"THEN json_extract({row}.value,'$.recovery_filename') "
        f"WHEN {row}.key IN ('library_sync_attempt','taste_saved_checkpoint','taste_saved_comparison') "
        f"OR {row}.key GLOB 'spotify_*_record:*' THEN {row}.value->>'recovery_filename' END"
    )


_SETTINGS_GUARD_BODY = (
    "BEGIN SELECT CASE "
    "WHEN NEW.key IN ('album_feedback','auth_expired_identities','last_sync_at','last_sync_attempt_at',"
    "'last_sync_outcome','library_sync_state','listening_album_pending','listening_playback_bindings',"
    "'radio_current_session','radio_playlist_a_ytm','radio_playlist_b_ytm','radio_playlist_ytm',"
    "'radio_session_playlist_ids','rec_artist_content_model','rec_artist_fit_inputs','rec_content_generation',"
    "'rec_content_genre_revision','rec_content_inputs','rec_content_model','rec_fit_inputs',"
    "'rec_group_shadow_checkpoint','rec_group_shadow_progress','rec_mode_fit_inputs','rec_preparation_basis',"
    "'rec_preparation_fit','rec_preparation_full','rec_selection_active_run','rec_selection_display_run',"
    "'rec_selection_live_run','rec_selection_restore','rec_vibe_version') "
    "OR substr(NEW.key,1,24)='enrich_provider_refresh:' "
    "OR substr(NEW.key,1,23)='discovery:artist-image:' "
    "OR substr(NEW.key,1,25)='discovery_tracks_fetched:' "
    "THEN RAISE(ABORT,'Collection state requires its domain owner') "
    "WHEN substr(NEW.key,1,18)='playlist_gc_retry:' "
    "OR NEW.key IN ('spotify_library_imported_playlists','spotify_library_imported_albums') "
    "OR substr(NEW.key,1,35)='spotify_library_imported_playlists:' "
    "OR substr(NEW.key,1,32)='spotify_library_imported_albums:' "
    "THEN RAISE(ABORT,'Workflow settings require their explicit owner') "
    "WHEN NEW.key IN ('radio_seed_offer','rec_autotune_result') "
    "THEN RAISE(ABORT,'Saved recommendation output requires its domain owner') "
    "WHEN NEW.key='spotify_library_import_job' "
    "THEN RAISE(ABORT,'Spotify import state requires its job owner') "
    "WHEN NEW.key IN ('ppr_experiment_decisions','taste_comparison_baseline_v2','taste_settings_checkpoint_v1') "
    "THEN RAISE(ABORT,'Taste controls require their domain owner') END; END"
)

_FILE_CONTRACT_BODY = (
    "BEGIN SELECT CASE "
    "WHEN CASE NEW.kind "
    "WHEN 'metadata-delivery' THEN length(NEW.owner_id)<>64 OR NEW.owner_id GLOB '*[^0-9a-f]*' "
    "WHEN 'runtime-metadata' THEN json_type(NEW.owner_id) IS NOT 'array' "
    "OR json_array_length(NEW.owner_id)<>4 "
    "OR coalesce(NEW.owner_id->>0,'') NOT IN ('alternatives','native','choices','conflicts','history') "
    "OR json_type(NEW.owner_id,'$[1]') IS NOT 'text' OR length(NEW.owner_id->>1)=0 "
    "OR json_type(NEW.owner_id,'$[2]') IS NOT 'text' OR length(NEW.owner_id->>2)=0 "
    "OR json_type(NEW.owner_id,'$[3]') NOT IN ('null','integer') "
    "WHEN 'listening-evidence' THEN json_type(NEW.owner_id) IS NOT 'array' "
    "OR json_array_length(NEW.owner_id)<>2 "
    "OR coalesce(NEW.owner_id->>0,'') NOT IN ('opportunity','response','forecast','artifact','report','checkpoint') "
    "OR json_type(NEW.owner_id,'$[1]') IS NOT 'text' "
    "WHEN 'profile' THEN NEW.owner_id NOT IN ('recording','source') "
    "ELSE 0 END "
    "OR (NEW.kind IN ('metadata-delivery','runtime-metadata','listening-evidence',"
    "'profile','prediction-provenance') AND NEW.byte_size>8388608) "
    "THEN RAISE(ABORT,'Invalid file receipt owner or size') "
    "WHEN NEW.kind='recommendation-output' AND CASE "
    "WHEN NOT json_valid(NEW.owner_id) THEN 1 ELSE "
    "json_type(NEW.owner_id) IS NOT 'array' OR json_array_length(NEW.owner_id)<>4 "
    "OR json_type(NEW.owner_id,'$[0]') IS NOT 'integer' OR NEW.owner_id->>0<=0 "
    "OR json_type(NEW.owner_id,'$[1]') IS NOT 'text' OR json_type(NEW.owner_id,'$[2]') IS NOT 'text' "
    "OR json_type(NEW.owner_id,'$[3]') IS NOT 'text' OR NEW.byte_size>1048576 END "
    "THEN RAISE(ABORT,'Invalid recommendation file receipt') "
    "WHEN NEW.kind='vibe-model' AND "
    "(CAST(NEW.owner_id AS INTEGER)<=0 OR NEW.owner_id IS NOT CAST(CAST(NEW.owner_id AS INTEGER) AS TEXT)) "
    "THEN RAISE(ABORT,'Invalid shared Vibe model file identity') END; END"
)

CONSOLIDATED_TRIGGERS = {
    # Track source triggers (merged legacy youtube_items / unresolved_items logic)
    'rec_capture_track_sources_update': (
        'CREATE TRIGGER rec_capture_track_sources_update AFTER UPDATE ON track_sources '
        'WHEN OLD.recording_id IS NOT NEW.recording_id OR OLD.video_id IS NOT NEW.video_id '
        'OR (NEW.video_id IS NOT NULL AND ('
        'OLD.available IS NOT NEW.available OR OLD.title IS NOT NEW.title '
        'OR OLD.artist IS NOT NEW.artist OR OLD.album IS NOT NEW.album '
        'OR OLD.mb_year IS NOT NEW.mb_year OR OLD.duration_s IS NOT NEW.duration_s '
        'OR OLD.video_type IS NOT NEW.video_type OR OLD.loudness IS NOT NEW.loudness '
        'OR OLD.dynamic_complexity IS NOT NEW.dynamic_complexity)) '
        + _SINGLE_REFRESH
    ),
    'rec_content_track_sources_insert': (
        'CREATE TRIGGER rec_content_track_sources_insert AFTER INSERT ON track_sources '
        'WHEN NEW.recording_id IS NOT NULL '
        'BEGIN INSERT INTO content_refreshes(identity_key,bump) '
        'SELECT identity_key,1 FROM recordings WHERE id=NEW.recording_id AND identity_key IS NOT NULL; END'
    ),
    'rec_content_track_sources_delete': (
        'CREATE TRIGGER rec_content_track_sources_delete AFTER DELETE ON track_sources '
        'WHEN OLD.recording_id IS NOT NULL '
        'BEGIN INSERT INTO content_refreshes(identity_key,bump) '
        'SELECT identity_key,1 FROM recordings WHERE id=OLD.recording_id AND identity_key IS NOT NULL; END'
    ),
    'rec_content_track_sources_update': (
        'CREATE TRIGGER rec_content_track_sources_update AFTER UPDATE ON track_sources '
        'WHEN OLD.recording_id IS NOT NEW.recording_id OR OLD.video_id IS NOT NEW.video_id '
        'OR OLD.available IS NOT NEW.available OR OLD.title IS NOT NEW.title '
        'OR OLD.artist IS NOT NEW.artist OR OLD.album IS NOT NEW.album '
        'OR OLD.mb_year IS NOT NEW.mb_year OR OLD.duration_s IS NOT NEW.duration_s '
        'OR OLD.video_type IS NOT NEW.video_type OR OLD.loudness IS NOT NEW.loudness '
        'OR OLD.dynamic_complexity IS NOT NEW.dynamic_complexity '
        'BEGIN INSERT INTO content_refreshes(identity_key,bump) '
        'SELECT identity_key,1 FROM recordings '
        'WHERE id IN (OLD.recording_id,NEW.recording_id) AND identity_key IS NOT NULL; END'
    ),
    # Consolidated collection_recovery_changed_* (3 per table)
    'collection_recovery_changed_settings_delete': (
        'CREATE TRIGGER collection_recovery_changed_settings_delete AFTER DELETE ON settings '
        f'WHEN ({_settings_recovery("OLD")}) IS NOT NULL {_RECOVERY_BUMP}'
    ),
    'collection_recovery_changed_settings_insert': (
        'CREATE TRIGGER collection_recovery_changed_settings_insert AFTER INSERT ON settings '
        f'WHEN ({_settings_recovery("NEW")}) IS NOT NULL {_RECOVERY_BUMP}'
    ),
    'collection_recovery_changed_settings_update': (
        'CREATE TRIGGER collection_recovery_changed_settings_update AFTER UPDATE OF key,value ON settings '
        f'WHEN ({_settings_recovery("OLD")}) IS NOT ({_settings_recovery("NEW")}) '
        f'OR (OLD.key IS NOT NEW.key AND ({_settings_recovery("OLD")}) IS NOT NULL) {_RECOVERY_BUMP}'
    ),
    'collection_recovery_changed_actions_delete': (
        'CREATE TRIGGER collection_recovery_changed_actions_delete AFTER DELETE ON actions '
        f"WHEN OLD.recovery_filename IS NOT NULL OR OLD.backup_inventory <> '[]' {_RECOVERY_BUMP}"
    ),
    'collection_recovery_changed_actions_insert': (
        'CREATE TRIGGER collection_recovery_changed_actions_insert AFTER INSERT ON actions '
        f"WHEN NEW.recovery_filename IS NOT NULL OR NEW.backup_inventory <> '[]' {_RECOVERY_BUMP}"
    ),
    'collection_recovery_changed_actions_update': (
        'CREATE TRIGGER collection_recovery_changed_actions_update '
        'AFTER UPDATE OF id,recovery_filename,backup_inventory ON actions '
        'WHEN OLD.recovery_filename IS NOT NEW.recovery_filename '
        'OR OLD.backup_inventory IS NOT NEW.backup_inventory '
        'OR (OLD.id IS NOT NEW.id AND (OLD.recovery_filename IS NOT NULL OR NEW.recovery_filename IS NOT NULL '
        f"OR OLD.backup_inventory <> '[]' OR NEW.backup_inventory <> '[]')) {_RECOVERY_BUMP}"
    ),
    'collection_recovery_changed_playlist_scopes_delete': (
        'CREATE TRIGGER collection_recovery_changed_playlist_scopes_delete AFTER DELETE ON playlist_scopes '
        f'WHEN OLD.canvas_recovery_filename IS NOT NULL OR OLD.recipe_recovery_filename IS NOT NULL {_RECOVERY_BUMP}'
    ),
    'collection_recovery_changed_playlist_scopes_insert': (
        'CREATE TRIGGER collection_recovery_changed_playlist_scopes_insert AFTER INSERT ON playlist_scopes '
        f'WHEN NEW.canvas_recovery_filename IS NOT NULL OR NEW.recipe_recovery_filename IS NOT NULL {_RECOVERY_BUMP}'
    ),
    'collection_recovery_changed_playlist_scopes_update': (
        'CREATE TRIGGER collection_recovery_changed_playlist_scopes_update '
        'AFTER UPDATE OF id,canvas_id,canvas_recovery_filename,recipe_id,recipe_recovery_filename ON playlist_scopes '
        'WHEN OLD.canvas_recovery_filename IS NOT NEW.canvas_recovery_filename '
        'OR OLD.recipe_recovery_filename IS NOT NEW.recipe_recovery_filename '
        'OR ((OLD.id IS NOT NEW.id OR OLD.canvas_id IS NOT NEW.canvas_id) '
        'AND (OLD.canvas_recovery_filename IS NOT NULL OR NEW.canvas_recovery_filename IS NOT NULL)) '
        'OR ((OLD.id IS NOT NEW.id OR OLD.recipe_id IS NOT NEW.recipe_id) '
        f'AND (OLD.recipe_recovery_filename IS NOT NULL OR NEW.recipe_recovery_filename IS NOT NULL)) {_RECOVERY_BUMP}'
    ),
    'collection_recovery_changed_action_steps_update': (
        'CREATE TRIGGER collection_recovery_changed_action_steps_update '
        'AFTER UPDATE OF id,recovery_filename ON action_steps '
        'WHEN OLD.recovery_filename IS NOT NEW.recovery_filename '
        f'OR (OLD.id IS NOT NEW.id AND (OLD.recovery_filename IS NOT NULL OR NEW.recovery_filename IS NOT NULL)) {_RECOVERY_BUMP}'
    ),
    'collection_recovery_changed_artists_update': (
        'CREATE TRIGGER collection_recovery_changed_artists_update '
        'AFTER UPDATE OF id,discovery_recovery_filename ON artists '
        'WHEN OLD.discovery_recovery_filename IS NOT NEW.discovery_recovery_filename '
        'OR (OLD.id IS NOT NEW.id AND (OLD.discovery_recovery_filename IS NOT NULL '
        f'OR NEW.discovery_recovery_filename IS NOT NULL)) {_RECOVERY_BUMP}'
    ),
    'collection_recovery_changed_radio_sessions_update': (
        'CREATE TRIGGER collection_recovery_changed_radio_sessions_update '
        'AFTER UPDATE OF id,recovery_filename ON radio_sessions '
        'WHEN OLD.recovery_filename IS NOT NEW.recovery_filename '
        f'OR (OLD.id IS NOT NEW.id AND (OLD.recovery_filename IS NOT NULL OR NEW.recovery_filename IS NOT NULL)) {_RECOVERY_BUMP}'
    ),
    'collection_recovery_changed_road_trip_recipes_update': (
        'CREATE TRIGGER collection_recovery_changed_road_trip_recipes_update '
        'AFTER UPDATE OF id,draft_id,recovery_filename ON road_trip_recipes '
        'WHEN OLD.recovery_filename IS NOT NEW.recovery_filename '
        'OR ((OLD.id IS NOT NEW.id OR OLD.draft_id IS NOT NEW.draft_id) '
        f'AND (OLD.recovery_filename IS NOT NULL OR NEW.recovery_filename IS NOT NULL)) {_RECOVERY_BUMP}'
    ),
    # Consolidated settings retired-key guards
    'collection_settings_insert': (
        f'CREATE TRIGGER collection_settings_insert BEFORE INSERT ON settings {_SETTINGS_GUARD_BODY}'
    ),
    'collection_settings_update': (
        f'CREATE TRIGGER collection_settings_update BEFORE UPDATE OF key ON settings {_SETTINGS_GUARD_BODY}'
    ),
    # Consolidated collection_file_writes contract guards
    'collection_file_contract_insert': (
        f'CREATE TRIGGER collection_file_contract_insert BEFORE INSERT ON collection_file_writes {_FILE_CONTRACT_BODY}'
    ),
    'collection_file_contract_update': (
        'CREATE TRIGGER collection_file_contract_update '
        f'BEFORE UPDATE OF kind,owner_id,byte_size ON collection_file_writes {_FILE_CONTRACT_BODY}'
    ),
}

NEW_TRIGGERS = (
    'collection_recovery_changed_settings_delete',
    'collection_recovery_changed_settings_insert',
    'collection_recovery_changed_settings_update',
    'collection_recovery_changed_playlist_scopes_delete',
    'collection_recovery_changed_playlist_scopes_insert',
    'collection_recovery_changed_playlist_scopes_update',
)

_PREDECESSOR_FILE_CONTRACTS = {
    'collection_file_contract_insert': (
        "CREATE TRIGGER collection_file_contract_insert BEFORE INSERT ON collection_file_writes\n"
        "            WHEN CASE NEW.kind\n"
        "                WHEN 'metadata-delivery' THEN length(NEW.owner_id)<>64 OR NEW.owner_id GLOB '*[^0-9a-f]*'\n"
        "                WHEN 'runtime-metadata' THEN json_type(NEW.owner_id) IS NOT 'array'\n"
        "                    OR json_array_length(NEW.owner_id)<>4\n"
        "                    OR coalesce(NEW.owner_id->>0,'') NOT IN ('alternatives','native','choices','conflicts','history')\n"
        "                    OR json_type(NEW.owner_id,'$[1]') IS NOT 'text' OR length(NEW.owner_id->>1)=0\n"
        "                    OR json_type(NEW.owner_id,'$[2]') IS NOT 'text' OR length(NEW.owner_id->>2)=0\n"
        "                    OR json_type(NEW.owner_id,'$[3]') NOT IN ('null','integer')\n"
        "                WHEN 'listening-evidence' THEN json_type(NEW.owner_id) IS NOT 'array'\n"
        "                    OR json_array_length(NEW.owner_id)<>2\n"
        "                    OR coalesce(NEW.owner_id->>0,'') NOT IN ('opportunity','response','forecast','artifact','report','checkpoint')\n"
        "                    OR json_type(NEW.owner_id,'$[1]') IS NOT 'text'\n"
        "                WHEN 'profile' THEN NEW.owner_id NOT IN ('recording','source')\n"
        "                ELSE 0 END\n"
        "                OR (NEW.kind IN ('metadata-delivery','runtime-metadata','listening-evidence',\n"
        "                    'profile','prediction-provenance') AND NEW.byte_size>8388608)\n"
        "            BEGIN SELECT RAISE(ABORT,'Invalid file receipt owner or size'); END"
    ),
    'collection_file_contract_update': (
        "CREATE TRIGGER collection_file_contract_update BEFORE UPDATE OF kind,owner_id,byte_size ON collection_file_writes\n"
        "            WHEN CASE NEW.kind\n"
        "                WHEN 'metadata-delivery' THEN length(NEW.owner_id)<>64 OR NEW.owner_id GLOB '*[^0-9a-f]*'\n"
        "                WHEN 'runtime-metadata' THEN json_type(NEW.owner_id) IS NOT 'array'\n"
        "                    OR json_array_length(NEW.owner_id)<>4\n"
        "                    OR coalesce(NEW.owner_id->>0,'') NOT IN ('alternatives','native','choices','conflicts','history')\n"
        "                    OR json_type(NEW.owner_id,'$[1]') IS NOT 'text' OR length(NEW.owner_id->>1)=0\n"
        "                    OR json_type(NEW.owner_id,'$[2]') IS NOT 'text' OR length(NEW.owner_id->>2)=0\n"
        "                    OR json_type(NEW.owner_id,'$[3]') NOT IN ('null','integer')\n"
        "                WHEN 'listening-evidence' THEN json_type(NEW.owner_id) IS NOT 'array'\n"
        "                    OR json_array_length(NEW.owner_id)<>2\n"
        "                    OR coalesce(NEW.owner_id->>0,'') NOT IN ('opportunity','response','forecast','artifact','report','checkpoint')\n"
        "                    OR json_type(NEW.owner_id,'$[1]') IS NOT 'text'\n"
        "                WHEN 'profile' THEN NEW.owner_id NOT IN ('recording','source')\n"
        "                ELSE 0 END\n"
        "                OR (NEW.kind IN ('metadata-delivery','runtime-metadata','listening-evidence',\n"
        "                    'profile','prediction-provenance') AND NEW.byte_size>8388608)\n"
        "            BEGIN SELECT RAISE(ABORT,'Invalid file receipt owner or size'); END"
    ),
}


def predecessor(statements):
    """Restore pre-consolidation triggers for validating databases before C293."""
    release = {_OBJECT.match(sql).group(1): sql for sql in destination_schema.release_definition()['statements']}
    replaced = set(CONSOLIDATED_TRIGGERS) | set(PAIRED_REC_CAPTURE_TRIGGERS) | {'rec_capture_album_publication'}
    new_only = set(NEW_TRIGGERS)
    result = []
    for sql in statements:
        name = _OBJECT.match(sql).group(1)
        if name in new_only:
            continue
        if name in _PREDECESSOR_FILE_CONTRACTS:
            result.append(_PREDECESSOR_FILE_CONTRACTS[name])
        elif name in replaced:
            result.append(release[name])
        else:
            result.append(sql)
    present = {_OBJECT.match(sql).group(1) for sql in result}
    for name in DROPPED_TRIGGERS:
        if name not in present:
            result.append(release[name])
    return tuple(result)


def install(conn, _context):
    for name in DROPPED_TRIGGERS:
        conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
    for name in PAIRED_REC_CAPTURE_TRIGGERS:
        row = conn.execute("SELECT sql FROM sqlite_schema WHERE type='trigger' AND name=?", (name,)).fetchone()
        if row is None or _SINGLE_REFRESH not in row[0]:
            raise MigrationError(f'Unexpected paired refresh trigger: {name}')
        conn.execute(f'DROP TRIGGER "{name}"')
        conn.execute(row[0].replace(_SINGLE_REFRESH, _BOTH_REVISIONS, 1))
    pub = conn.execute(
        "SELECT sql FROM sqlite_schema WHERE type='trigger' AND name='rec_capture_album_publication'"
    ).fetchone()
    if pub is None or _DUAL_REFRESH not in pub[0]:
        raise MigrationError('Unexpected album publication refresh trigger')
    conn.execute('DROP TRIGGER rec_capture_album_publication')
    conn.execute(pub[0].replace(_DUAL_REFRESH, _BOTH_REVISIONS, 1))
    for name, sql in CONSOLIDATED_TRIGGERS.items():
        conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
        conn.execute(sql)


def validate(conn):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    lingering = [name for name in DROPPED_TRIGGERS if name in present]
    if lingering:
        raise MigrationError('Consolidated trigger still installed: ' + lingering[0])
    removed = set()
    if conn.execute('SELECT 1 FROM schema_changes WHERE name=?', ('remove_catalog_refresh_triggers',)).fetchone():
        from .remove_catalog_refresh_triggers import NAMES
        removed.update(NAMES)
    if conn.execute('SELECT 1 FROM schema_changes WHERE name=?', ('remove_recovery_reference_triggers',)).fetchone():
        from .remove_recovery_reference_triggers import NAMES
        removed.update(NAMES)
    if conn.execute('SELECT 1 FROM schema_changes WHERE name=?', ('remove_recovery_operation_triggers',)).fetchone():
        from .remove_recovery_operation_triggers import NAMES
        removed.update(NAMES)
    if conn.execute('SELECT 1 FROM schema_changes WHERE name=?', ('remove_artist_credit_triggers',)).fetchone():
        from .remove_artist_credit_triggers import NAMES
        removed.update(NAMES)
    if conn.execute('SELECT 1 FROM schema_changes WHERE name=?',
                    ('remove_recommendation_input_triggers',)).fetchone():
        from .remove_recommendation_input_triggers import NAMES
        removed.update(NAMES)
    if conn.execute('SELECT 1 FROM schema_changes WHERE name=?',
                    ('remove_playlist_and_playback_refresh_triggers',)).fetchone():
        from .remove_playlist_and_playback_refresh_triggers import NAMES
        removed.update(NAMES)
    if conn.execute('SELECT 1 FROM schema_changes WHERE name=?', ('remove_feedback_write_triggers',)).fetchone():
        from .remove_feedback_write_triggers import NAMES
        removed.update(NAMES)
    if conn.execute('SELECT 1 FROM schema_changes WHERE name=?', ('remove_domain_integrity_guards',)).fetchone():
        from .remove_domain_integrity_guards import NAMES
        removed.update(NAMES)
    if conn.execute('SELECT 1 FROM schema_changes WHERE name=?', ('remove_remaining_schema_triggers',)).fetchone():
        from .remove_remaining_schema_triggers import NAMES
        removed.update(NAMES)
    missing = [name for name in (*CONSOLIDATED_TRIGGERS, *PAIRED_REC_CAPTURE_TRIGGERS, 'rec_capture_album_publication')
               if name not in present and name not in removed]
    if missing:
        raise MigrationError('Consolidated trigger is missing: ' + missing[0])
