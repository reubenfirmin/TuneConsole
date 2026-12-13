"""Compact repeated provider selection history and superseded YouTube version groups."""
import json

from yt_playlist.repos import metadata_history, recording_relationships

NAME = 'compact_metadata_and_relationship_history'


def _legacy_compact_provider_history(conn):
    for recording_id, raw in conn.execute(
        "SELECT id,metadata_provider_history FROM recordings WHERE metadata_provider_history<>'[]'"
    ).fetchall():
        events = json.loads(raw)
        latest = {}
        for index, event in enumerate(events):
            latest[event[1], event[2]] = index
        if len(latest) == len(events):
            continue
        kept = [events[index] for index in sorted(latest.values())]
        conn.execute(
            'UPDATE recordings SET metadata_provider_history=? WHERE id=?',
            (json.dumps(kept, allow_nan=False, separators=(',', ':')), recording_id),
        )


def install(conn, _context):
    if conn.execute(
        "SELECT 1 FROM pragma_table_info('recordings') WHERE name='metadata_provider_history'"
    ).fetchone():
        _legacy_compact_provider_history(conn)
    else:
        metadata_history.compact_provider_history(conn)
    recording_relationships.prune_superseded_youtube_version_groups(conn)


def validate(conn):
    pass
