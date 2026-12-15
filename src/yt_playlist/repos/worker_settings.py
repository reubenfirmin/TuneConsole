"""Read and update named worker settings inside the caller's transaction."""
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core.db_revisions import setting_reads
from yt_playlist.repos import worker_documents

_COLLECTION_STATE_KEYS = frozenset({
    'album_feedback', 'auth_expired_identities', 'last_sync_at', 'last_sync_attempt_at',
    'last_sync_outcome', 'library_sync_state', 'listening_album_pending',
    'listening_playback_bindings', 'radio_current_session', 'radio_playlist_a_ytm',
    'radio_playlist_b_ytm', 'radio_playlist_ytm', 'radio_session_playlist_ids',
    'rec_artist_content_model', 'rec_artist_fit_inputs', 'rec_content_generation',
    'rec_content_genre_revision', 'rec_content_inputs', 'rec_content_model',
    'rec_fit_inputs', 'rec_group_shadow_checkpoint', 'rec_group_shadow_progress',
    'rec_mode_fit_inputs', 'rec_preparation_basis', 'rec_preparation_fit',
    'rec_preparation_full', 'rec_selection_active_run', 'rec_selection_display_run',
    'rec_selection_live_run', 'rec_selection_restore', 'rec_vibe_version',
})
_COLLECTION_STATE_PREFIXES = (
    'enrich_provider_refresh:',
    'discovery:artist-image:',
    'discovery_tracks_fetched:',
)
_WORKFLOW_KEYS = frozenset({'spotify_library_imported_playlists', 'spotify_library_imported_albums'})
_WORKFLOW_PREFIXES = (
    'playlist_gc_retry:',
    'spotify_library_imported_playlists:',
    'spotify_library_imported_albums:',
)
_RECOMMENDATION_OUTPUT_KEYS = frozenset({'radio_seed_offer', 'rec_autotune_result'})
_TASTE_CONTROL_KEYS = frozenset({
    'ppr_experiment_decisions',
    'taste_comparison_baseline_v2',
    'taste_settings_checkpoint_v1',
})
_RETIRED_SETTING_KEYS = frozenset({
    'artist_start_music_draft',
    'bridge_paired',
    'catalog_identity_version',
    'confirmed_rating_action_id_high_water',
    'content_fit_version',
    'discovery_enrichment_audit_requeued',
    'enrich_active_run_id',
    'enrich_caught_up_at',
    'enrich_ts_backfilled',
    'enrich_unattempted_batch_repaired',
    'experiment_decision_history',
    'graph_initial_sweep_complete',
    'group_input_serial',
    'home_mix_tuning_updated_at',
    'home_mix_vibe',
    'home_mix_vibe_updated_at',
    'home_revisit_cursor',
    'last_plays_sync_at',
    'like_ratchet_repaired',
    'local_filename_formats',
    'metadata_choice_id_high_water',
    'metadata_history_high_water',
    'metadata_runtime_active',
    'playlist_canvas_id_high_water',
    'playlist_created_at_backfilled',
    'playlist_recipe_id_high_water',
    'radio_used_seed_menu',
    'rec_selection_paused',
    'recommendation_refresh_acknowledged',
    'recommendation_refresh_revision',
    'recording_mix_selection_ready',
    'recording_relationship_revision',
    'spotify_imported_at',
    'spotify_library_imported_at',
    'takeout_imported_at',
    'taste_session_weights_v1',
    'trend_spotlight_last_shown_at',
    'trend_spotlight_last_signature',
    'verified_imports_repaired',
    'auto_sync_plays',
    'bridge_token',
    'discovery:album_cursor',
    'home_stance',
    'radio_active',
    'rec_content_cov_bucket',
    'repair_phantom_takeout_seen',
})
_RETIRED_SETTING_PREFIXES = ('discovery:scanned:',)


def require_plain_setting_key(key):
    if not isinstance(key, str):
        return
    if key in _COLLECTION_STATE_KEYS or key.startswith(_COLLECTION_STATE_PREFIXES):
        raise sqlite3.IntegrityError('Collection state requires its domain owner')
    if key in _WORKFLOW_KEYS or key.startswith(_WORKFLOW_PREFIXES):
        raise sqlite3.IntegrityError('Workflow settings require their explicit owner')
    if key in _RECOMMENDATION_OUTPUT_KEYS:
        raise sqlite3.IntegrityError('Saved recommendation output requires its domain owner')
    if key == 'spotify_library_import_job':
        raise sqlite3.IntegrityError('Spotify import state requires its job owner')
    if key in _TASTE_CONTROL_KEYS:
        raise sqlite3.IntegrityError('Taste controls require their domain owner')
    if key in _RETIRED_SETTING_KEYS or key.startswith(_RETIRED_SETTING_PREFIXES):
        raise sqlite3.IntegrityError('Retired or file-owned setting cannot be written to settings')
    if key.startswith('musical_group_evidence:'):
        raise sqlite3.IntegrityError('Musical group evidence references are immutable')


def number(conn, key):
    return int(read(conn, key))


def read_document(conn, key, default=None):
    if key in worker_documents.KEYS:
        return worker_documents.read_document(conn, key, default)
    return read(conn, key, default)


def save_document(conn, key, value):
    if key in worker_documents.KEYS:
        worker_documents.write_document(conn, key, value)
        return
    save(conn, key, value)


def read(conn, key, default=None):
    if key in worker_documents.KEYS:
        return worker_documents.get(conn, key, default)
    with setting_reads(conn, (key,)):
        row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return row[0] if row is not None else default


def save(conn, key, value):
    if key in worker_documents.KEYS:
        worker_documents.put(conn, {key: value})
        return
    if value is None:
        conn.execute('DELETE FROM settings WHERE key=?', (key,))
    else:
        require_plain_setting_key(key)
        conn.execute('INSERT INTO settings(key,value) VALUES (?,?) '
                     'ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value',
                     (key, value))


def increment(conn, key):
    require_plain_setting_key(key)
    conn.execute('UPDATE settings SET value=CAST(value AS INTEGER)+1 WHERE key=?', (key,))
