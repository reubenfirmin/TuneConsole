"""Selected provider history and corrections owned by the affected recording.

An optional ninth event member retains the evidence for a source-field repair
in managed files; the eight relational fields keep the history view invariant.
"""
import math
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core.metadata_values import CANONICAL_FIELDS, corrected_field_bit
from yt_playlist.repos import catalog_metadata, recording_selection
from yt_playlist.repos.state_document_files import REDIRECTS

TABLE = 'recording_metadata_events'
VIEW = 'recording_metadata_history'


def _split_value(value):
    if value is None:
        return None, None, None
    if isinstance(value, bool):
        return None, int(value), None
    if isinstance(value, bytes):
        return None, None, value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError('Non-finite metadata history value')
        return None, value, None
    if isinstance(value, str):
        return value, None, None
    raise ValueError('Unsupported metadata history value type')


def _normalize_timestamp(at):
    timestamp = int(at) if isinstance(at, bool) else at
    if type(timestamp) not in (int, float) or not math.isfinite(timestamp):
        raise ValueError('Non-finite metadata history timestamp')
    return timestamp


def _next_identity(conn):
    max_id = conn.execute(f'SELECT COALESCE(MAX(id), 0) FROM {TABLE}').fetchone()[0]
    try:
        pending = conn.execute(
            "SELECT COALESCE(MAX(subject_id), 0) FROM collection_file_writes "
            "WHERE kind='runtime-metadata' AND receipt_subkind='history'"
        ).fetchone()[0]
    except sqlite3.OperationalError as error:
        if 'no such' not in str(error):
            raise
        pending = 0
    return max(max_id, pending) + 1


def _row_value(row):
    if row['blob_value'] is not None:
        return bytes(row['blob_value'])
    if row['number_value'] is not None:
        num = row['number_value']
        return int(num) if isinstance(num, float) and num.is_integer() else num
    return row['text_value']


def _row_matches_value(row, text_val, num_val, blob_val):
    if blob_val is not None:
        return row['blob_value'] is not None and bytes(row['blob_value']) == blob_val
    if num_val is not None:
        return row['number_value'] is not None and row['number_value'] == num_val
    if text_val is not None:
        return row['text_value'] == text_val
    return row['text_value'] is None and row['number_value'] is None and row['blob_value'] is None


def event_evidence_map(conn, recording):
    return REDIRECTS.read(conn, f'metadata-events:{recording}') or {}


def event_tuples(conn, recording, *, operation=None, operations=None):
    clause = ''
    params = [recording]
    if operation is not None:
        clause = ' AND operation=?'
        params.append(operation)
    elif operations is not None:
        marks = ','.join('?' for _ in operations)
        clause = f' AND operation IN ({marks})'
        params.extend(operations)
    rows = conn.execute(
        f'SELECT id,entry_id,field,source,operation,text_value,number_value,blob_value,genre_key,changed_at '
        f'FROM {TABLE} WHERE recording_id=?{clause} ORDER BY id',
        params,
    ).fetchall()
    if not rows:
        return []
    proofs = event_evidence_map(conn, recording)
    result = []
    for row in rows:
        item = [
            row['id'],
            row['entry_id'],
            row['field'],
            row['source'],
            row['operation'],
            _row_value(row),
            row['genre_key'],
            row['changed_at'],
        ]
        ev = proofs.get(str(row['id']))
        if ev is not None:
            item.append(ev)
        result.append(item)
    return result


def selections(conn, recording):
    """Read this recording's latest selected value and original attribution."""
    return {event[2]: event for event in event_tuples(conn, recording, operation='select')}


def corrections(conn, recording):
    """Read this recording's ordered explicit edit/resolve/reset events."""
    return event_tuples(conn, recording, operations=('edit', 'resolve', 'reset'))


def compact_provider_history(conn):
    """Keep only the latest select event per (entry_id, field) on every recording."""
    to_delete = conn.execute(
        f'''SELECT id, recording_id FROM (
            SELECT id, recording_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY recording_id, entry_id, field ORDER BY id DESC
                   ) AS rn
            FROM {TABLE}
            WHERE operation='select'
        ) WHERE rn > 1'''
    ).fetchall()
    if not to_delete:
        return 0, 0
    by_recording = {}
    for event_id, rec_id in to_delete:
        by_recording.setdefault(rec_id, set()).add(event_id)
    conn.executemany(f'DELETE FROM {TABLE} WHERE id=?', [(eid,) for eid, _ in to_delete])
    if REDIRECTS.available(conn):
        for rec_id, removed_ids in by_recording.items():
            doc = REDIRECTS.read(conn, f'metadata-events:{rec_id}')
            if not doc:
                continue
            remaining = {k: v for k, v in doc.items() if int(k) not in removed_ids}
            if len(remaining) != len(doc):
                if remaining:
                    REDIRECTS.write(conn, f'metadata-events:{rec_id}', remaining)
                else:
                    REDIRECTS.clear(conn, f'metadata-events:{rec_id}')
    return len(by_recording), len(to_delete)


def append(conn, entry, recording, field, source, operation, value, at, *, genre_key=None, evidence=None):
    if operation not in ('select', 'edit', 'resolve', 'reset') or at is None:
        raise ValueError('Invalid metadata history event')
    timestamp = _normalize_timestamp(at)
    text_val, num_val, blob_val = _split_value(value)
    if conn.execute('SELECT 1 FROM recordings WHERE id=?', (recording,)).fetchone() is None:
        raise ValueError('Unknown recording for metadata history')
    if operation == 'select':
        matches = conn.execute(
            f'SELECT id,source,text_value,number_value,blob_value,genre_key,changed_at '
            f"FROM {TABLE} WHERE recording_id=? AND entry_id IS ? AND field=? AND operation='select' "
            'ORDER BY id',
            (recording, entry, field),
        ).fetchall()
        proofs = None
        if matches:
            previous = matches[-1]
            proofs = dict(REDIRECTS.read(conn, f'metadata-events:{recording}') or {})
            previous_evidence = proofs.get(str(previous['id']))
            if (
                len(matches) == 1
                and previous['source'] == source
                and _row_matches_value(previous, text_val, num_val, blob_val)
                and previous['genre_key'] == genre_key
                and previous_evidence == evidence
                and timestamp >= previous['changed_at']
            ):
                return
        identity = _next_identity(conn)
        if matches:
            conn.executemany(f'DELETE FROM {TABLE} WHERE id=?', [(m['id'],) for m in matches])
        conn.execute(
            f'INSERT INTO {TABLE}('
            'id,recording_id,entry_id,field,source,operation,text_value,number_value,blob_value,genre_key,changed_at'
            ') VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            (identity, recording, entry, field, source, operation, text_val, num_val, blob_val, genre_key, timestamp),
        )
        if proofs is None and evidence is not None:
            proofs = dict(REDIRECTS.read(conn, f'metadata-events:{recording}') or {})
        if proofs is not None:
            changed_doc = False
            for m in matches:
                if str(m['id']) in proofs:
                    del proofs[str(m['id'])]
                    changed_doc = True
            if evidence is not None:
                proofs[str(identity)] = evidence
                changed_doc = True
            if changed_doc:
                if proofs:
                    REDIRECTS.write(conn, f'metadata-events:{recording}', proofs)
                else:
                    REDIRECTS.clear(conn, f'metadata-events:{recording}')
        _refresh_source(conn, recording, field)
        return

    identity = _next_identity(conn)
    if entry is not None:
        bit = corrected_field_bit(field)
        conn.execute(
            'UPDATE track_sources SET corrected_fields_mask = corrected_fields_mask | ? '
            'WHERE id=? AND (corrected_fields_mask & ?) = 0',
            (bit, entry, bit),
        )
    conn.execute(
        f'INSERT INTO {TABLE}('
        'id,recording_id,entry_id,field,source,operation,text_value,number_value,blob_value,genre_key,changed_at'
        ') VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (identity, recording, entry, field, source, operation, text_val, num_val, blob_val, genre_key, timestamp),
    )
    if evidence is not None:
        proofs = dict(REDIRECTS.read(conn, f'metadata-events:{recording}') or {})
        proofs[str(identity)] = evidence
        REDIRECTS.write(conn, f'metadata-events:{recording}', proofs)
    if field in CANONICAL_FIELDS:
        catalog_metadata.refresh_recordings(conn, (recording,))
    _refresh_source(conn, recording, field)


def _refresh_source(conn, recording, field):
    if field in ('album', 'duration_s', 'mb_year', 'available'):
        recording_selection.refresh(conn, (recording,))


def routine_selections(conn, *, after_id=0, limit=2048):
    """Find one page of automatic selections that carry no repair evidence."""
    rows = conn.execute(
        f"SELECT id, recording_id FROM {TABLE} "
        "WHERE operation='select' AND id>? ORDER BY id LIMIT ?",
        (int(after_id), int(limit)),
    ).fetchall()
    if not rows:
        return [], 0
    next_cursor = rows[-1][0] if len(rows) == limit else 0
    by_recording = {}
    for event_id, rec_id in rows:
        by_recording.setdefault(rec_id, []).append(event_id)
    redirects_available = REDIRECTS.available(conn)
    removable = []
    for rec_id, ids in by_recording.items():
        proofs = (REDIRECTS.read(conn, f'metadata-events:{rec_id}') or {}) if redirects_available else {}
        for event_id in ids:
            if str(event_id) not in proofs:
                removable.append((event_id,))
    return removable, next_cursor


def prune_routine_selections(conn, *, after_id=0, limit=2048):
    """Recheck the repair evidence in the transaction that removes the rows."""
    if not conn.in_transaction:
        raise RuntimeError('Metadata history pruning requires an outer transaction')
    removable, next_cursor = routine_selections(conn, after_id=after_id, limit=limit)
    if removable:
        conn.executemany(f'DELETE FROM {TABLE} WHERE id=?', removable)
    return len(removable), next_cursor
