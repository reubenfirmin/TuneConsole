"""Upgrade pending observations and action recovery before workers start."""
import json
from pathlib import Path

from yt_playlist.core import collection_recovery, fao, file_paths
from yt_playlist.core.file_paths import document_record_id as record_id, document_record_path as record_path
from yt_playlist.core.playback_inbox_file import InboxFile, validate_capture
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import collection_documents, collection_recovery_epoch
from .collection_file_layout import read_old
from .managed_layout import superseded

NAME = 'playback_action_formats'


def decode_inbox(data):
    queue = json.loads(data)
    if (not isinstance(queue, dict) or queue.get('format') != 1
            or type(queue.get('sequence')) is not int or queue['sequence'] < 0
            or not isinstance(queue.get('captures'), list)):
        raise MigrationError('Invalid playback feedback queue')
    return queue


def _observation(row):
    # The three raw capture kinds carry their original event as the body.
    if row['kind'] not in {'player', 'live', 'rating'} and 'data' in row['body']:
        return {**row, 'body': {'data': row['body']['data']}}
    return row


def upgrade_inbox(inbox):
    """Convert either single-file or per-event captures without renumbering."""
    if not inbox.path.parent.exists():
        return
    with inbox.admission():
        marker = inbox.path.parent / 'format'
        if inbox.path.exists():
            queue = decode_inbox(fao.read(inbox.path).bytes)
        elif marker.exists() and fao.read(marker).bytes == b'3':
            inbox._delete(marker)
            return
        else:
            queue = {'sequence': 0, 'captures': []}
        pending = {}
        sequences = set()
        for row in queue['captures']:
            validate_capture(row)
            if row['capture_id'] in pending or row['sequence'] in sequences:
                raise MigrationError('Duplicate playback journal identity or sequence')
            pending[row['capture_id']] = _observation(row)
            sequences.add(row['sequence'])

        # An interrupted conversion can leave individual records alongside the
        # original queue. Only accept the same capture at the same position.
        high = max(queue['sequence'], max(sequences, default=0))
        for row in inbox.rows(ordered=True):
            current = _observation(row)
            previous = pending.pop(row['capture_id'], None)
            if previous != current and (previous is not None or row['sequence'] in sequences):
                raise MigrationError('Conflicting playback observations')
            if current != row:
                inbox._publish(current)
            high = max(high, row['sequence'])
        for row in pending.values():
            inbox._publish(row)
        if high > inbox._sequence():
            inbox._save_sequence(high)
        if inbox.path.exists():
            for row in queue['captures']:
                if json.loads(fao.read(inbox._record(row)).bytes) != _observation(row):
                    raise MigrationError('Playback journal upgrade lost an observation')
            inbox._delete(inbox.path)
        if marker.exists():
            inbox._delete(marker)


def _convert_action(kind, value):
    if kind == 'action-draft':
        return value if isinstance(value, dict) else dict(params=value, undo=None)
    if not value.get('undo'):
        return value
    undo = json.loads(value['undo'])
    journal = undo.get('recovery') if isinstance(undo, dict) else None
    if not isinstance(journal, dict) or journal.get('version') != 1:
        return value
    # SQL step positions already use backup-first order. Keep every recorded
    # marker, created playlist, conflict baseline and completed phase.
    journal['steps'].sort(key=lambda step: step['kind'] != 'backup')
    journal['version'] = 2
    return {**value, 'undo': json.dumps(undo)}


def _actions(conn, context):
    changed = False
    for owner, action, filename, digest, size in conn.execute(
            "SELECT id,kind,recovery_filename,recovery_digest,recovery_bytes FROM actions WHERE kind<>'tv_launch'"):
        kind = 'action-draft' if action == 'merge_draft' else 'action'
        value, age = read_old(filename, digest, size, kind=kind, owner=owner, with_age=True)
        converted = _convert_action(kind, value)
        if converted == value:
            continue
        reference = collection_documents.publish(conn, kind, owner, converted, age=age)
        if collection_recovery.read(*reference, kind=kind, owner=owner) != converted:
            raise MigrationError('Incomplete action recovery conversion')
        conn.execute('UPDATE actions SET recovery_filename=?,recovery_digest=?,recovery_bytes=? WHERE id=?',
                     (*reference, owner))
        identity = record_id(filename)
        if identity is not None:
            if Path(filename) != record_path(collection_recovery.directory(conn), identity):
                raise MigrationError('Unexpected action recovery file location')
            conn.execute('DELETE FROM collection_file_writes WHERE id=? AND kind=? AND owner_id=?',
                         (identity, kind, str(owner)))
            superseded(context, filename)
        changed = True
    if changed:
        collection_recovery_epoch.changed(conn)

    # An imported pending deletion might already have reached the provider.
    # Persist that fact so all readers and subsequent claims require reconciliation.
    conn.execute("UPDATE action_steps SET phase='uncertain',outcome='unknown' "
                 "WHERE operation='delete_playlist' AND phase='pending' AND outcome='not_sent' "
                 "AND action_id IN (SELECT id FROM actions WHERE idempotency_key='legacy-action:'||id)")


def install(conn, context):
    _actions(conn, context)
    upgrade_inbox(InboxFile(file_paths.directory(conn, 'playback-feedback') / 'inbox.json'))


def validate(conn):
    pass  # File contents are checked during conversion. No schema change.
