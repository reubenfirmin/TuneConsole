"""Read and update named worker settings inside the caller's transaction."""
import sqlite3

from yt_playlist.core.db_revisions import setting_reads
from yt_playlist.core.sql import in_placeholders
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
    if key.startswith('musical_group_evidence:'):
        raise sqlite3.IntegrityError('Musical group evidence references are immutable')


def number(conn, key):
    return int(read(conn, key))


def numbers(conn, *keys):
    marks = in_placeholders(keys)
    with setting_reads(conn, keys):
        values = dict(conn.execute(f'SELECT key,value FROM settings WHERE key IN ({marks})', keys))
    return tuple(int(values[key]) for key in keys)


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
