"""Remove 38 single-owner validation, immutability, and retention triggers after repository cutover."""
from ..schema_contract import MigrationError

NAME = 'remove_domain_integrity_guards'
PREDECESSOR_TRIGGERS = {
    'album_playback_scope_insert': (
        "CREATE TRIGGER album_playback_scope_insert BEFORE INSERT ON albums\n"
        "            WHEN NEW.playback_revision IS NOT NULL AND NOT EXISTS(\n"
        "                SELECT 1 FROM playlist_scopes s WHERE s.id=NEW.playback_playlist_scope_id\n"
        "                AND (s.kind='shared' OR (s.kind='account' AND s.account_id=NEW.playback_account_id)))\n"
        "            BEGIN SELECT RAISE(ABORT,'Album playback playlist belongs to another account'); END"
    ),
    'album_playback_scope_update': (
        "CREATE TRIGGER album_playback_scope_update BEFORE UPDATE OF playback_account_id,playback_source_browse_id,playback_playlist_scope_id,playback_opportunity_id,playback_action_id,playback_started_at,playback_revision ON albums\n"
        "            WHEN NEW.playback_revision IS NOT NULL AND NOT EXISTS(\n"
        "                SELECT 1 FROM playlist_scopes s WHERE s.id=NEW.playback_playlist_scope_id\n"
        "                AND (s.kind='shared' OR (s.kind='account' AND s.account_id=NEW.playback_account_id)))\n"
        "            BEGIN SELECT RAISE(ABORT,'Album playback playlist belongs to another account'); END"
    ),
    'audio_annotation_immutable': (
        "CREATE TRIGGER audio_annotation_immutable BEFORE UPDATE ON audio_annotations\n"
        "        BEGIN SELECT RAISE(ABORT,'Supersede an annotation instead of rewriting its judgment'); END"
    ),
    'audio_annotation_retained': (
        "CREATE TRIGGER audio_annotation_retained BEFORE DELETE ON audio_annotations\n"
        "        BEGIN SELECT RAISE(ABORT,'Annotation history must be retained'); END"
    ),
    'collection_settings_insert': (
        "CREATE TRIGGER collection_settings_insert BEFORE INSERT ON settings BEGIN SELECT CASE WHEN NEW.key IN ('album_feedback','auth_expired_identities','last_sync_at','last_sync_attempt_at','last_sync_outcome','library_sync_state','listening_album_pending','listening_playback_bindings','radio_current_session','radio_playlist_a_ytm','radio_playlist_b_ytm','radio_playlist_ytm','radio_session_playlist_ids','rec_artist_content_model','rec_artist_fit_inputs','rec_content_generation','rec_content_genre_revision','rec_content_inputs','rec_content_model','rec_fit_inputs','rec_group_shadow_checkpoint','rec_group_shadow_progress','rec_mode_fit_inputs','rec_preparation_basis','rec_preparation_fit','rec_preparation_full','rec_selection_active_run','rec_selection_display_run','rec_selection_live_run','rec_selection_restore','rec_vibe_version') OR substr(NEW.key,1,24)='enrich_provider_refresh:' OR substr(NEW.key,1,23)='discovery:artist-image:' OR substr(NEW.key,1,25)='discovery_tracks_fetched:' THEN RAISE(ABORT,'Collection state requires its domain owner') WHEN substr(NEW.key,1,18)='playlist_gc_retry:' OR NEW.key IN ('spotify_library_imported_playlists','spotify_library_imported_albums') OR substr(NEW.key,1,35)='spotify_library_imported_playlists:' OR substr(NEW.key,1,32)='spotify_library_imported_albums:' THEN RAISE(ABORT,'Workflow settings require their explicit owner') WHEN NEW.key IN ('radio_seed_offer','rec_autotune_result') THEN RAISE(ABORT,'Saved recommendation output requires its domain owner') WHEN NEW.key='spotify_library_import_job' THEN RAISE(ABORT,'Spotify import state requires its job owner') WHEN NEW.key IN ('ppr_experiment_decisions','taste_comparison_baseline_v2','taste_settings_checkpoint_v1') THEN RAISE(ABORT,'Taste controls require their domain owner') END; END"
    ),
    'collection_settings_update': (
        "CREATE TRIGGER collection_settings_update BEFORE UPDATE OF key ON settings BEGIN SELECT CASE WHEN NEW.key IN ('album_feedback','auth_expired_identities','last_sync_at','last_sync_attempt_at','last_sync_outcome','library_sync_state','listening_album_pending','listening_playback_bindings','radio_current_session','radio_playlist_a_ytm','radio_playlist_b_ytm','radio_playlist_ytm','radio_session_playlist_ids','rec_artist_content_model','rec_artist_fit_inputs','rec_content_generation','rec_content_genre_revision','rec_content_inputs','rec_content_model','rec_fit_inputs','rec_group_shadow_checkpoint','rec_group_shadow_progress','rec_mode_fit_inputs','rec_preparation_basis','rec_preparation_fit','rec_preparation_full','rec_selection_active_run','rec_selection_display_run','rec_selection_live_run','rec_selection_restore','rec_vibe_version') OR substr(NEW.key,1,24)='enrich_provider_refresh:' OR substr(NEW.key,1,23)='discovery:artist-image:' OR substr(NEW.key,1,25)='discovery_tracks_fetched:' THEN RAISE(ABORT,'Collection state requires its domain owner') WHEN substr(NEW.key,1,18)='playlist_gc_retry:' OR NEW.key IN ('spotify_library_imported_playlists','spotify_library_imported_albums') OR substr(NEW.key,1,35)='spotify_library_imported_playlists:' OR substr(NEW.key,1,32)='spotify_library_imported_albums:' THEN RAISE(ABORT,'Workflow settings require their explicit owner') WHEN NEW.key IN ('radio_seed_offer','rec_autotune_result') THEN RAISE(ABORT,'Saved recommendation output requires its domain owner') WHEN NEW.key='spotify_library_import_job' THEN RAISE(ABORT,'Spotify import state requires its job owner') WHEN NEW.key IN ('ppr_experiment_decisions','taste_comparison_baseline_v2','taste_settings_checkpoint_v1') THEN RAISE(ABORT,'Taste controls require their domain owner') END; END"
    ),
    'discovery_candidate_source': (
        "CREATE TRIGGER discovery_candidate_source\n"
        "        BEFORE UPDATE OF discovery_entry_id,id ON recordings WHEN NEW.discovery_entry_id IS NOT NULL\n"
        "        AND NOT EXISTS(SELECT 1 FROM track_sources WHERE id=NEW.discovery_entry_id AND recording_id=NEW.id)\n"
        "        BEGIN SELECT RAISE(ABORT,'Discovery representative belongs to another recording'); END"
    ),
    'discovery_candidate_source_insert': (
        "CREATE TRIGGER discovery_candidate_source_insert\n"
        "        BEFORE INSERT ON recordings WHEN NEW.discovery_entry_id IS NOT NULL\n"
        "        AND NOT EXISTS(SELECT 1 FROM track_sources WHERE id=NEW.discovery_entry_id AND recording_id=NEW.id)\n"
        "        BEGIN SELECT RAISE(ABORT,'Discovery representative belongs to another recording'); END"
    ),
    'discovery_entry_reassociation': (
        "CREATE TRIGGER discovery_entry_reassociation\n"
        "        BEFORE UPDATE OF recording_id ON track_sources\n"
        "        WHEN EXISTS(SELECT 1 FROM recordings WHERE discovery_entry_id=OLD.id AND id<>NEW.recording_id)\n"
        "        BEGIN SELECT RAISE(ABORT,'Replace discovery representative before reassociation'); END"
    ),
    'genre_catalog_redirect_insert': (
        "CREATE TRIGGER genre_catalog_redirect_insert BEFORE INSERT ON genre_catalog\n"
        "WHEN NEW.redirect_key IS NOT NULL AND EXISTS(\n"
        "    SELECT 1 FROM genre_catalog\n"
        "    WHERE (key=NEW.redirect_key AND redirect_key IS NOT NULL) OR redirect_key=NEW.key)\n"
        "BEGIN SELECT RAISE(ABORT,'Genre redirects must point directly to a current identity'); END"
    ),
    'genre_catalog_redirect_retained': (
        "CREATE TRIGGER genre_catalog_redirect_retained BEFORE DELETE ON genre_catalog\n"
        "WHEN OLD.redirect_key IS NOT NULL\n"
        "BEGIN SELECT RAISE(ABORT,'Genre merge lineage is retained'); END"
    ),
    'genre_catalog_redirect_update': (
        "CREATE TRIGGER genre_catalog_redirect_update BEFORE UPDATE OF key,redirect_key ON genre_catalog\n"
        "WHEN (OLD.redirect_key IS NOT NULL AND (NEW.redirect_key IS NULL OR OLD.key<>NEW.key)) OR (\n"
        "    NEW.redirect_key IS NOT NULL AND EXISTS(SELECT 1 FROM genre_catalog\n"
        "        WHERE (key=NEW.redirect_key AND redirect_key IS NOT NULL) OR redirect_key=OLD.key))\n"
        "BEGIN SELECT RAISE(ABORT,'Genre redirects must point directly to a current identity'); END"
    ),
    'group_evidence_setting_update': (
        "CREATE TRIGGER group_evidence_setting_update BEFORE UPDATE ON settings\n"
        "        WHEN OLD.key GLOB 'musical_group_evidence:*' OR NEW.key GLOB 'musical_group_evidence:*'\n"
        "        BEGIN SELECT RAISE(ABORT,'Musical group evidence references are immutable'); END"
    ),
    'immutable_metadata_conflict_subject': (
        "CREATE TRIGGER immutable_metadata_conflict_subject\n"
        "        BEFORE UPDATE OF entry_id,recording_id,field_scope,field,runtime_id ON metadata_conflicts\n"
        "        BEGIN SELECT RAISE(ABORT,'Metadata conflict subject is immutable'); END"
    ),
    'immutable_playlist_scope_identity': (
        "CREATE TRIGGER immutable_playlist_scope_identity BEFORE UPDATE OF id,provider_playlist_id,account_id,kind ON playlist_scopes WHEN NEW.id IS NOT OLD.id OR (NEW.provider_playlist_id IS NOT OLD.provider_playlist_id AND NOT (OLD.kind='app' AND (OLD.provider_playlist_id IS NULL OR NEW.provider_playlist_id IS NULL))) OR NEW.account_id IS NOT OLD.account_id OR NEW.kind IS NOT OLD.kind BEGIN SELECT RAISE(ABORT,'Durable playlist scope identity is immutable'); END"
    ),
    'installed_taste_axis_guard_insert': (
        "CREATE TRIGGER installed_taste_axis_guard_insert BEFORE INSERT ON main.taste_axes WHEN (COALESCE((NEW.kind IN ('genre','family','other','unresolved_genre') AND (\n"
        "    (NEW.kind='genre' AND NEW.genre_key IS NOT NULL AND NEW.family_key IS NULL AND NEW.value IS NULL AND NEW.resolution_reason IS NULL)\n"
        " OR (NEW.kind='family' AND NEW.family_key IS NOT NULL AND NEW.genre_key IS NULL AND NEW.value IS NULL AND NEW.resolution_reason IS NULL)\n"
        " OR (NEW.kind='other' AND NEW.genre_key IS NULL AND NEW.family_key IS NULL AND NEW.value IS NOT NULL AND length(NEW.value)>0\n"
        "     AND NEW.value NOT LIKE 'genre:%' AND NEW.value NOT LIKE 'family:%' AND NEW.resolution_reason IS NULL)\n"
        " OR (NEW.kind='unresolved_genre' AND NEW.genre_key IS NULL AND NEW.family_key IS NULL AND NEW.value IS NOT NULL\n"
        "     AND NEW.resolution_reason IN ('unknown_genre','ambiguous_genre')))),0)) IS NOT 1 BEGIN SELECT RAISE(ABORT,'Invalid future taste axis; historical audit is separate'); END"
    ),
    'installed_taste_axis_guard_update': (
        "CREATE TRIGGER installed_taste_axis_guard_update BEFORE UPDATE ON main.taste_axes WHEN (COALESCE((NEW.kind IN ('genre','family','other','unresolved_genre') AND (\n"
        "    (NEW.kind='genre' AND NEW.genre_key IS NOT NULL AND NEW.family_key IS NULL AND NEW.value IS NULL AND NEW.resolution_reason IS NULL)\n"
        " OR (NEW.kind='family' AND NEW.family_key IS NOT NULL AND NEW.genre_key IS NULL AND NEW.value IS NULL AND NEW.resolution_reason IS NULL)\n"
        " OR (NEW.kind='other' AND NEW.genre_key IS NULL AND NEW.family_key IS NULL AND NEW.value IS NOT NULL AND length(NEW.value)>0\n"
        "     AND NEW.value NOT LIKE 'genre:%' AND NEW.value NOT LIKE 'family:%' AND NEW.resolution_reason IS NULL)\n"
        " OR (NEW.kind='unresolved_genre' AND NEW.genre_key IS NULL AND NEW.family_key IS NULL AND NEW.value IS NOT NULL\n"
        "     AND NEW.resolution_reason IN ('unknown_genre','ambiguous_genre')))),0)) IS NOT 1 BEGIN SELECT RAISE(ABORT,'Invalid future taste axis; historical audit is separate'); END"
    ),
    'play_event_membership_insert': (
        "CREATE TRIGGER play_event_membership_insert BEFORE INSERT ON play_events WHEN NEW.membership_ref_id IS NOT NULL AND NEW.local_capture_id IS NULL AND NOT EXISTS(SELECT 1 FROM playlists m JOIN playlist_scopes s ON s.id=m.playlist_scope_id WHERE m.id=NEW.membership_ref_id AND m.account_id=NEW.account_id AND (NEW.playlist_ytm_id=s.provider_playlist_id OR NEW.playlist_ytm_id='RDAMPL'||s.provider_playlist_id)) BEGIN SELECT RAISE(ABORT,'Listening membership disagrees with captured account or playlist'); END"
    ),
    'play_event_membership_update': (
        "CREATE TRIGGER play_event_membership_update BEFORE UPDATE ON play_events WHEN NEW.membership_ref_id IS NOT NULL AND NEW.local_capture_id IS NULL AND NOT EXISTS(SELECT 1 FROM playlists m JOIN playlist_scopes s ON s.id=m.playlist_scope_id WHERE m.id=NEW.membership_ref_id AND m.account_id=NEW.account_id AND (NEW.playlist_ytm_id=s.provider_playlist_id OR NEW.playlist_ytm_id='RDAMPL'||s.provider_playlist_id)) BEGIN SELECT RAISE(ABORT,'Listening membership disagrees with captured account or playlist'); END"
    ),
    'playlist_items_active_owner_insert': (
        "CREATE TRIGGER playlist_items_active_owner_insert BEFORE INSERT ON playlist_items WHEN NOT EXISTS(SELECT 1 FROM playlists p WHERE p.id=NEW.playlist_id AND p.is_current=1 AND ((p.account_id IS NULL)=(NEW.recording_id IS NOT NULL) OR (NEW.recording_id IS NOT NULL AND EXISTS(SELECT 1 FROM playlist_scopes s WHERE s.id=p.playlist_scope_id AND s.kind IN ('app','shared'))))) BEGIN SELECT RAISE(ABORT,'Playlist entry does not have an active owner'); END"
    ),
    'playlist_items_active_owner_update': (
        "CREATE TRIGGER playlist_items_active_owner_update BEFORE UPDATE OF playlist_id,recording_id ON playlist_items WHEN NOT EXISTS(SELECT 1 FROM playlists p WHERE p.id=NEW.playlist_id AND p.is_current=1 AND ((p.account_id IS NULL)=(NEW.recording_id IS NOT NULL) OR (NEW.recording_id IS NOT NULL AND EXISTS(SELECT 1 FROM playlist_scopes s WHERE s.id=p.playlist_scope_id AND s.kind IN ('app','shared'))))) BEGIN SELECT RAISE(ABORT,'Playlist entry does not have an active owner'); END"
    ),
    'playlists_membership_update': (
        "CREATE TRIGGER playlists_membership_update BEFORE UPDATE ON playlists WHEN NEW.id IS NOT OLD.id OR NEW.playlist_scope_id IS NOT OLD.playlist_scope_id OR (NEW.account_id IS NOT OLD.account_id AND NOT (OLD.account_id IS NULL AND NEW.account_id IS NOT NULL AND EXISTS(SELECT 1 FROM playlist_scopes s WHERE s.id=OLD.playlist_scope_id AND s.kind='app'))) OR NEW.is_current>OLD.is_current BEGIN SELECT RAISE(ABORT,'Playlist membership identity is immutable'); END"
    ),
    'playlists_retire_empty': (
        "CREATE TRIGGER playlists_retire_empty BEFORE UPDATE OF is_current ON playlists WHEN OLD.is_current=1 AND NEW.is_current=0 AND EXISTS(SELECT 1 FROM playlist_items WHERE playlist_id=OLD.id) BEGIN SELECT RAISE(ABORT,'Remove playlist tracks before retiring the membership'); END"
    ),
    'playlists_scope_insert': (
        "CREATE TRIGGER playlists_scope_insert BEFORE INSERT ON playlists WHEN NEW.playlist_scope_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM playlist_scopes s WHERE s.id=NEW.playlist_scope_id AND ((s.kind='app' AND s.account_id IS NULL) OR (NEW.is_current=0 AND (s.kind<>'account' OR s.account_id=NEW.account_id)) OR (s.kind='account' AND s.account_id=NEW.account_id AND s.provider_playlist_id IN ('LM','SE')) OR (s.kind='shared' AND s.account_id IS NULL AND s.provider_playlist_id NOT IN ('LM','SE')))) BEGIN SELECT RAISE(ABORT,'Playlist scope does not match its account and provider'); END"
    ),
    'playlists_scope_update': (
        "CREATE TRIGGER playlists_scope_update BEFORE UPDATE ON playlists WHEN NEW.playlist_scope_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM playlist_scopes s WHERE s.id=NEW.playlist_scope_id AND ((s.kind='app' AND s.account_id IS NULL) OR (NEW.is_current=0 AND (s.kind<>'account' OR s.account_id=NEW.account_id)) OR (s.kind='account' AND s.account_id=NEW.account_id AND s.provider_playlist_id IN ('LM','SE')) OR (s.kind='shared' AND s.account_id IS NULL AND s.provider_playlist_id NOT IN ('LM','SE')))) BEGIN SELECT RAISE(ABORT,'Playlist scope does not match its account and provider'); END"
    ),
    'prepared_recording_inputs_owner_insert': (
        "CREATE TRIGGER prepared_recording_inputs_owner_insert BEFORE INSERT ON prepared_recording_inputs WHEN EXISTS(SELECT 1 FROM recordings WHERE id=NEW.recording_id AND redirect_recording_id IS NOT NULL) BEGIN SELECT RAISE(ABORT,'Prepared input owner is retired'); END"
    ),
    'prepared_recording_inputs_owner_update': (
        "CREATE TRIGGER prepared_recording_inputs_owner_update BEFORE UPDATE ON prepared_recording_inputs WHEN EXISTS(SELECT 1 FROM recordings WHERE id=NEW.recording_id AND redirect_recording_id IS NOT NULL) BEGIN SELECT RAISE(ABORT,'Prepared input owner is retired'); END"
    ),
    'radio_queue_subject_insert': (
        "CREATE TRIGGER radio_queue_subject_insert BEFORE INSERT ON radio_queue_items\n"
        "WHEN NEW.video_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM track_sources WHERE video_id=NEW.video_id AND recording_id=NEW.recording_id)\n"
        " OR (NEW.entry_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM track_sources WHERE id=NEW.entry_id AND recording_id=NEW.recording_id AND video_id IS NEW.video_id))\n"
        "BEGIN SELECT RAISE(ABORT,'Radio source belongs to another recording'); END"
    ),
    'radio_queue_subject_update': (
        "CREATE TRIGGER radio_queue_subject_update BEFORE UPDATE ON radio_queue_items\n"
        "WHEN NEW.video_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM track_sources WHERE video_id=NEW.video_id AND recording_id=NEW.recording_id)\n"
        " OR (NEW.entry_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM track_sources WHERE id=NEW.entry_id AND recording_id=NEW.recording_id AND video_id IS NEW.video_id))\n"
        "BEGIN SELECT RAISE(ABORT,'Radio source belongs to another recording'); END"
    ),
    'radio_retains_playlist_scope_delete': (
        "CREATE TRIGGER radio_retains_playlist_scope_delete BEFORE DELETE ON playlist_scopes\n"
        "            WHEN OLD.radio_origin=1\n"
        "            BEGIN SELECT RAISE(ABORT,'Radio retains this playlist scope'); END"
    ),
    'radio_retains_playlist_scope_rekey': (
        "CREATE TRIGGER radio_retains_playlist_scope_rekey BEFORE UPDATE OF id ON playlist_scopes\n"
        "            WHEN NEW.id IS NOT OLD.id AND OLD.radio_origin=1\n"
        "            BEGIN SELECT RAISE(ABORT,'Radio retains this playlist scope'); END"
    ),
    'radio_session_scope_insert': (
        "CREATE TRIGGER radio_session_scope_insert BEFORE INSERT ON radio_sessions\n"
        "WHEN NEW.playlist_scope_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM playlist_scopes s\n"
        " WHERE s.id=NEW.playlist_scope_id AND ((s.kind='app' AND NEW.account_id IS NULL) OR s.kind='shared' OR (s.kind='account' AND s.account_id=NEW.account_id)))\n"
        "BEGIN SELECT RAISE(ABORT,'Radio playlist belongs to another account'); END"
    ),
    'radio_session_scope_update': (
        "CREATE TRIGGER radio_session_scope_update BEFORE UPDATE ON radio_sessions\n"
        "WHEN NEW.playlist_scope_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM playlist_scopes s\n"
        " WHERE s.id=NEW.playlist_scope_id AND ((s.kind='app' AND NEW.account_id IS NULL) OR s.kind='shared' OR (s.kind='account' AND s.account_id=NEW.account_id)))\n"
        "BEGIN SELECT RAISE(ABORT,'Radio playlist belongs to another account'); END"
    ),
    'recording_relationship_revision_subject': (
        "CREATE TRIGGER recording_relationship_revision_subject\n"
        "        BEFORE INSERT ON recording_relationships\n"
        "        WHEN NEW.previous_id IS NOT NULL AND NOT EXISTS (\n"
        "            SELECT 1 FROM recording_relationships p WHERE p.id=NEW.previous_id\n"
        "              AND p.recording_id=NEW.recording_id AND p.kind=NEW.kind\n"
        "              AND p.work_id IS NEW.work_id AND p.related_recording_id IS NEW.related_recording_id\n"
        "              AND p.version_group_id IS NEW.version_group_id\n"
        "        ) BEGIN SELECT RAISE(ABORT,'Relationship revision changed its subject'); END"
    ),
    'recording_vibes_insert': (
        "CREATE TRIGGER recording_vibes_insert BEFORE INSERT ON recording_vibes WHEN NEW.measurement_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM measurements m WHERE m.id=NEW.measurement_id AND m.source=NEW.source AND m.score=NEW.score AND m.support=NEW.support) OR NEW.prediction_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM predictions p WHERE p.id=NEW.prediction_id AND p.score=NEW.score AND p.support=NEW.support AND p.kind=NEW.source AND (p.lineage_complete=0 OR p.provenance_state='ready')) BEGIN SELECT RAISE(ABORT,'Current vibe does not match its original score'); END"
    ),
    'recording_vibes_update': (
        "CREATE TRIGGER recording_vibes_update BEFORE UPDATE ON recording_vibes WHEN NEW.measurement_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM measurements m WHERE m.id=NEW.measurement_id AND m.source=NEW.source AND m.score=NEW.score AND m.support=NEW.support) OR NEW.prediction_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM predictions p WHERE p.id=NEW.prediction_id AND p.score=NEW.score AND p.support=NEW.support AND p.kind=NEW.source AND (p.lineage_complete=0 OR p.provenance_state='ready')) BEGIN SELECT RAISE(ABORT,'Current vibe does not match its original score'); END"
    ),
    'retained_album_playback': (
        "CREATE TRIGGER retained_album_playback BEFORE DELETE ON albums\n"
        "        WHEN OLD.playback_revision IS NOT NULL\n"
        "        BEGIN SELECT RAISE(ABORT,'Album still owns pending playback'); END"
    ),
    'sample_attributes_identity': (
        "CREATE TRIGGER sample_attributes_identity BEFORE UPDATE OF recording_id ON sample_attributes WHEN NEW.recording_id<>OLD.recording_id AND EXISTS (SELECT 1 FROM measurement_samples WHERE sample_id=OLD.id) BEGIN SELECT RAISE(ABORT,'Retire measurement sample links before reassociation'); END"
    ),
}
NAMES = tuple(PREDECESSOR_TRIGGERS)


def predecessor(statements):
    return (*statements, *(PREDECESSOR_TRIGGERS[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete domain integrity guards inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit domain integrity guards remain')
