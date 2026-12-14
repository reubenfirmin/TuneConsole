"""Eliminate remaining JSON blobs, internal runtime state, and retired flags from settings (#2308)."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.core.sql import in_placeholders
from yt_playlist.repos import recording_selection
from yt_playlist.repos.state_document_files import (
    HOME,
    LOCAL,
    PLAYBACK,
    PREPARATION,
    REDIRECTS,
    SYNC,
    TASTE,
    WORKERS,
)

NAME = 'retire_settings_json_and_runtime_state'

REFRESH_REVISION_COLUMN = (
    "refresh_revision INTEGER NOT NULL DEFAULT 1 "
    "CHECK(typeof(refresh_revision)='integer' AND refresh_revision>=0)"
)
REFRESH_ACKNOWLEDGED_COLUMN = (
    "refresh_acknowledged INTEGER NOT NULL DEFAULT 0 "
    "CHECK(typeof(refresh_acknowledged)='integer' AND refresh_acknowledged>=0)"
)

_HISTORY_PROGRESS_KEYS = (
    'last_plays_sync_at',
    'verified_imports_repaired',
    'takeout_imported_at',
    'spotify_imported_at',
    'spotify_library_imported_at',
)

_SCALAR_OWNERS = {
    'home_mix_vibe': HOME,
    'home_mix_tuning_updated_at': HOME,
    'home_mix_vibe_updated_at': HOME,
    'home_revisit_cursor': HOME,
    'artist_start_music_draft': HOME,
    'radio_used_seed_menu': PLAYBACK,
    'rec_selection_paused': TASTE,
    'bridge_paired': SYNC,
    'enrich_active_run_id': WORKERS,
    'enrich_caught_up_at': WORKERS,
    'content_fit_version': PREPARATION,
}

RETIRED_SETTINGS = (
    # Remaining JSON documents
    'experiment_decision_history',
    'taste_session_weights_v1',
    'local_filename_formats',
    # Sync / import history progress
    *_HISTORY_PROGRESS_KEYS,
    # Scalar internal runtime state
    *_SCALAR_OWNERS,
    'graph_initial_sweep_complete',
    # Retired historical backfill / cutover flags
    'catalog_identity_version',
    'discovery_enrichment_audit_requeued',
    'enrich_ts_backfilled',
    'enrich_unattempted_batch_repaired',
    'like_ratchet_repaired',
    'playlist_created_at_backfilled',
    'metadata_runtime_active',
    # Retired / relocated counters and readiness flags
    'group_input_serial',
    'recording_mix_selection_ready',
    'playlist_recipe_id_high_water',
    'playlist_canvas_id_high_water',
    'metadata_choice_id_high_water',
    'metadata_history_high_water',
    'confirmed_rating_action_id_high_water',
    'recording_relationship_revision',
    'recommendation_refresh_revision',
    'recommendation_refresh_acknowledged',
)


def predecessor(statements):
    """Restore pre-C382 rec_vibe_pending columns."""
    result = []
    for sql in statements:
        if sql.startswith('CREATE TABLE rec_vibe_pending ('):
            sql = sql.replace(', ' + REFRESH_REVISION_COLUMN, '', 1)
            sql = sql.replace(', ' + REFRESH_ACKNOWLEDGED_COLUMN, '', 1)
        result.append(sql)
    return tuple(result)


def install(conn, _context):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(rec_vibe_pending)')}
    if 'refresh_revision' not in columns:
        conn.execute(f'ALTER TABLE rec_vibe_pending ADD COLUMN {REFRESH_REVISION_COLUMN}')
    if 'refresh_acknowledged' not in columns:
        conn.execute(f'ALTER TABLE rec_vibe_pending ADD COLUMN {REFRESH_ACKNOWLEDGED_COLUMN}')

    marks = in_placeholders(RETIRED_SETTINGS)
    rows = dict(conn.execute(f'SELECT key, value FROM settings WHERE key IN ({marks})', RETIRED_SETTINGS))

    if 'recommendation_refresh_revision' in rows or 'recommendation_refresh_acknowledged' in rows:
        rev = int(rows.get('recommendation_refresh_revision') or 1)
        ack = int(rows.get('recommendation_refresh_acknowledged') or 0)
        conn.execute(
            'UPDATE rec_vibe_pending SET refresh_revision=?, refresh_acknowledged=? WHERE position=0',
            (max(0, rev), max(0, ack)),
        )

    if conn.execute('SELECT 1 FROM recordings LIMIT 1').fetchone() and rows.get('recording_mix_selection_ready') != '1':
        conn.execute(recording_selection._refresh('SELECT id FROM recordings'))

    if raw := rows.get('experiment_decision_history'):
        parsed = json.loads(raw)
        if isinstance(parsed, list) and parsed:
            TASTE.write(conn, 'experiment_decision_history', parsed)

    if raw := rows.get('taste_session_weights_v1'):
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and parsed:
            TASTE.write(conn, 'taste_session_weights_v1', parsed)

    if raw := rows.get('local_filename_formats'):
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            LOCAL.write(conn, 'local_filename_formats', parsed)

    history = {key: rows[key] for key in _HISTORY_PROGRESS_KEYS if key in rows and rows[key] is not None}
    if history:
        existing = dict(SYNC.read(conn, 'history_progress') or {})
        existing.update(history)
        SYNC.write(conn, 'history_progress', existing)

    for key, owner in _SCALAR_OWNERS.items():
        if key in rows and rows[key] is not None:
            owner.write(conn, key, rows[key])

    if rows.get('graph_initial_sweep_complete') == '1':
        WORKERS.write(conn, 'graph_initial_sweep_complete', '1')

    if 'recording_relationship_revision' in rows and rows['recording_relationship_revision'] is not None:
        revision = int(rows['recording_relationship_revision'] or 0)
        if revision > 0:
            REDIRECTS.write(conn, 'relationship_revision', revision)

    conn.execute(f'DELETE FROM settings WHERE key IN ({marks})', RETIRED_SETTINGS)


def validate(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(rec_vibe_pending)')}
    if 'refresh_revision' not in columns or 'refresh_acknowledged' not in columns:
        raise MigrationError('Recommendation refresh revision columns are missing')
    marks = in_placeholders(RETIRED_SETTINGS)
    row = conn.execute(f'SELECT key FROM settings WHERE key IN ({marks}) LIMIT 1', RETIRED_SETTINGS).fetchone()
    if row is not None:
        raise MigrationError('Retired settings key remains: ' + row[0])
