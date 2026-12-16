"""Whole worker checkpoints and schedules, stored as managed documents."""
import json

from yt_playlist.repos.state_document_files import HOME, PLAYBACK, PREPARATION, SPOTIFY, SYNC, TASTE, WORKERS

SCALAR_OWNERS = {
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
    'graph_initial_sweep_complete': WORKERS,
    'content_fit_version': PREPARATION,
}
JSON_OWNERS = {
    **{name: WORKERS for name in WORKERS.names},
    **{name: SYNC for name in SYNC.names},
    'spotify_import_report': SPOTIFY,
    'taste_session_weights_v1': TASTE,
}
KEYS = frozenset((*JSON_OWNERS, *SCALAR_OWNERS))
DEFAULTS = {'metadata_expiry_checkpoint': {'gc_cursor': 0, 'gc_after': 0.0}}


def read_document(conn, key, default=None):
    if key in SCALAR_OWNERS:
        value = SCALAR_OWNERS[key].read(conn, key)
        return default if value is None else value
    value = JSON_OWNERS[key].read(conn, key)
    if value is None:
        if key in DEFAULTS:
            return dict(DEFAULTS[key])
        return default
    return value


def write_document(conn, key, value):
    if key in SCALAR_OWNERS:
        owner = SCALAR_OWNERS[key]
        if key == 'graph_initial_sweep_complete':
            if value is not None and str(value) == '1':
                owner.write(conn, key, '1')
            else:
                owner.clear(conn, key)
        elif value is None:
            owner.clear(conn, key)
        else:
            owner.write(conn, key, str(value))
        return
    owner = JSON_OWNERS[key]
    before = owner.read(conn, key) if key == 'library_sync_attempt' else None
    if value is None:
        owner.clear(conn, key)
    else:
        owner.write(conn, key, value)
    if key == 'library_sync_attempt':
        from yt_playlist.repos import collection_recovery_epoch
        fields = ('recovery_filename', 'recovery_digest', 'recovery_bytes')
        if tuple((before or {}).get(field) for field in fields) != tuple((value or {}).get(field) for field in fields):
            collection_recovery_epoch.changed(conn)


def get(conn, key, default=None):
    if key in SCALAR_OWNERS:
        value = read_document(conn, key, None)
        return default if value is None else str(value)
    value = read_document(conn, key, None)
    return json.dumps(value) if value is not None else default


def put(conn, values):
    for key, raw in values.items():
        if key in SCALAR_OWNERS:
            write_document(conn, key, raw)
            continue
        value = json.loads(raw) if isinstance(raw, str) else raw
        write_document(conn, key, value)
