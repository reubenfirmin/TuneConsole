"""Whole worker checkpoints and schedules, stored as managed documents."""
import json

from yt_playlist.repos.state_document_files import WORKERS, SYNC

KEYS = frozenset((*WORKERS.names, *SYNC.names))
DEFAULTS = {'metadata_expiry_checkpoint': {'gc_cursor': 0, 'gc_after': 0.0}}


def get(conn, key, default=None):
    value = (SYNC if key in SYNC.names else WORKERS).read(conn, key)
    if value is None:
        value = DEFAULTS.get(key)
    return json.dumps(value) if value is not None else default


def put(conn, values):
    for key, raw in values.items():
        owner = SYNC if key in SYNC.names else WORKERS
        before = owner.read(conn, key) if key == 'library_sync_attempt' else None
        value = json.loads(raw) if raw is not None else None
        if raw is None:
            owner.clear(conn, key)
        else:
            owner.write(conn, key, value)
        if key == 'library_sync_attempt':
            from yt_playlist.repos import collection_recovery_epoch
            fields = ('recovery_filename', 'recovery_digest', 'recovery_bytes')
            if tuple((before or {}).get(field) for field in fields) != tuple((value or {}).get(field) for field in fields):
                collection_recovery_epoch.changed(conn)
