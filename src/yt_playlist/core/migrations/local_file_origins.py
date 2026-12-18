"""Retire decoded-audio keys while retaining published file and recording IDs."""
import json

from yt_playlist.core.local_source_policy import SCAN_CHECKPOINT, display_metadata, file_origin
from yt_playlist.core.schema_contract import MigrationError


def apply(conn, context):
    from yt_playlist.repos import local_sources
    from yt_playlist.repos.state_document_files import LOCAL

    LOCAL.clear(conn, SCAN_CHECKPOINT)
    if not conn.execute("SELECT 1 FROM track_sources WHERE source_type='local' LIMIT 1").fetchone():
        return
    snapshot = local_sources.load(conn, context.now)
    sources = local_sources.registered_sources(conn)
    claimed = set()
    splits = []
    # Prefer present files, then the oldest registration. Only one file keeps
    # the old reference. Independent confirmations can still share a recording.
    for group in ('files', 'missing_files'):
        for identity, row in sorted(snapshot[group].items(), key=lambda pair: sources[pair[0]]['id']):
            digest = row.pop('audio_digest', None)
            if not digest:
                continue
            old = file_origin(json.dumps([digest, row.get('audio_layout'), row.get('duration')]))
            if old not in claimed:
                row['recording_origin'] = old
                claimed.add(old)
                continue
            source = sources[identity]
            new = file_origin(identity)
            # Publishing skips missing files. Split their unconfirmed recording
            # here so a later rescan cannot leave their playlist rows behind.
            if group == 'missing_files' and conn.execute(
                    'SELECT 1 FROM recordings WHERE id=? AND identity_key=?',
                    (source['recording_id'], '@local-recording:' + old)).fetchone():
                recording = local_sources._recording(conn, new, display_metadata(row), None, context.now)
                conn.execute('UPDATE track_sources SET recording_id=? WHERE id=?', (recording, source['id']))
                conn.execute('UPDATE play_events SET recording_id=? '
                             'WHERE local_entry_id=? AND local_recording_reference=?', (recording, source['id'], old))
            conn.execute('UPDATE play_events SET local_recording_reference=? '
                         'WHERE local_entry_id=? AND local_recording_reference=?', (new, source['id'], old))
            splits.append((source['id'], old, new))
    local_sources.publish(conn, snapshot, context.now)
    for entry, old, new in splits:
        conn.execute('''UPDATE playlist_items SET
            recording_id=(SELECT recording_id FROM track_sources WHERE id=?),
            recording_reference=CASE WHEN recording_reference=? THEN ? ELSE recording_reference END
            WHERE track_source_id=? AND (recording_reference=? OR recording_id=(
                SELECT id FROM recordings WHERE identity_key=?))''',
            (entry, old, new, entry, old, '@local-recording:' + old))
        conn.execute('''INSERT INTO item_ratings(recording_id,recording_reference,status,source,observed_at)
            SELECT s.recording_id,?,r.status,r.source,r.observed_at FROM item_ratings r
            JOIN track_sources s ON s.id=? WHERE r.account_id IS NULL AND r.recording_reference=?
            AND s.recording_id<>r.recording_id''', (new, entry, old))


def validate(conn):
    if conn.execute("SELECT 1 FROM track_sources WHERE source_type='local' AND local_id IS NULL LIMIT 1").fetchone():
        raise MigrationError('A local recording is missing its file identity')
