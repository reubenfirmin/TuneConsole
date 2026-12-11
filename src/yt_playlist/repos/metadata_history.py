"""Selected provider history and corrections owned by the affected recording.

An optional ninth event member retains the evidence for a source-field repair;
the first eight members keep the existing history projection unchanged.
"""
import json
import math
from yt_playlist.repos import worker_settings

VIEW = 'recording_metadata_history'
SELECTIONS = 'metadata_provider_history'
CORRECTIONS = 'metadata_corrections'
CORRECTED_FIELDS = 'metadata_corrected_fields'
SERIAL = 'metadata_history_high_water'


def event_sql(identity, entry, field, source, operation, value, genre, at):
    return f'''json_array({identity},{entry},{field},{source},{operation},
        CASE typeof({value}) WHEN 'real' THEN json(printf('%!0.26g',{value}))
             WHEN 'blob' THEN json_object('hex',hex({value})) ELSE {value} END,
        {genre},json(printf('%!0.26g',{at})))'''


def value_sql(event):
    value = f'{event}->5'
    return f"CASE json_type({value}) WHEN 'object' THEN unhex(({value})->>'hex') ELSE {event}->>5 END"


def events_sql(column):
    return f'''SELECT event.value->>0 AS id,event.value->>1 AS entry_id,r.id AS recording_id,
        event.value->>2 AS field,event.value->>3 AS source,event.value->>4 AS operation,
        {value_sql('event.value')} AS value,event.value->>6 AS genre_key,event.value->>7 AS changed_at
        FROM recordings r CROSS JOIN json_each(r.{column}) event WHERE r.{column}<>'[]' '''


def selections(conn, recording):
    """Read this recording's latest selected value and original attribution."""
    row = conn.execute(f'SELECT {SELECTIONS} FROM recordings WHERE id=?', (recording,)).fetchone()
    return {event[2]: event for event in json.loads(row[0])} if row else {}


def _encode_value(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, bytes):
        return {'hex': value.hex().upper()}
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError('Non-finite metadata history value')
    return value


def _values_equal(stored, incoming):
    encoded = _encode_value(incoming)
    if isinstance(encoded, dict):
        return (isinstance(stored, dict) and set(stored) == {'hex'}
                and isinstance(stored.get('hex'), str)
                and stored['hex'].upper() == encoded['hex'])
    if isinstance(stored, dict):
        return False
    return stored == encoded and (type(stored) is bool) == (type(encoded) is bool)


def compact_provider_history(conn):
    """Keep only the latest select event per (entry_id, field) on every recording."""
    rows_updated = 0
    events_removed = 0
    for recording_id, raw in conn.execute(
            f"SELECT id,{SELECTIONS} FROM recordings WHERE {SELECTIONS}<>'[]'").fetchall():
        events = json.loads(raw)
        latest = {}
        for index, event in enumerate(events):
            latest[event[1], event[2]] = index
        if len(latest) == len(events):
            continue
        kept = [events[index] for index in sorted(latest.values())]
        conn.execute(f'UPDATE recordings SET {SELECTIONS}=? WHERE id=?',
                     (json.dumps(kept, allow_nan=False, separators=(',', ':')), recording_id))
        rows_updated += 1
        events_removed += len(events) - len(kept)
    return rows_updated, events_removed


def append(conn, entry, recording, field, source, operation, value, at, *, genre_key=None, evidence=None):
    if operation not in ('select', 'edit', 'resolve', 'reset') or at is None:
        raise ValueError('Invalid metadata history event')
    if operation == 'select':
        row = conn.execute(f'SELECT {SELECTIONS} FROM recordings WHERE id=?', (recording,)).fetchone()
        if row is None:
            raise ValueError('Unknown recording for metadata history')
        events = json.loads(row[0])
        matches = [index for index, event in enumerate(events) if event[1] == entry and event[2] == field]
        if matches:
            previous = events[matches[-1]]
            previous_evidence = previous[8] if len(previous) > 8 else None
            if (len(matches) == 1 and previous[3] == source and _values_equal(previous[5], value)
                    and previous[6] == genre_key and previous_evidence == evidence
                    and at >= previous[7]):
                return
        identity = int(worker_settings.read(conn, SERIAL, '0')) + 1
        worker_settings.save(conn, SERIAL, str(identity))
        timestamp = int(at) if isinstance(at, bool) else at
        if isinstance(timestamp, float) and not math.isfinite(timestamp):
            raise ValueError('Non-finite metadata history timestamp')
        new_event = [identity, entry, field, source, operation, _encode_value(value), genre_key, timestamp]
        if evidence is not None:
            new_event.append(evidence)
        drop = set(matches)
        kept = [event for index, event in enumerate(events) if index not in drop]
        kept.append(new_event)
        conn.execute(f'UPDATE recordings SET {SELECTIONS}=? WHERE id=?',
                     (json.dumps(kept, allow_nan=False, separators=(',', ':')), recording))
        return
    identity = int(worker_settings.read(conn, SERIAL, '0')) + 1
    worker_settings.save(conn, SERIAL, str(identity))
    conn.execute(f'UPDATE track_sources SET {CORRECTED_FIELDS}=json_patch({CORRECTED_FIELDS},json_object(?,1)) '
                 f'WHERE id=? AND ({CORRECTED_FIELDS}->>?) IS NULL', (field, entry, field))
    event = event_sql(*(':identity', ':entry', ':field', ':source', ':operation', ':value', ':genre', ':at'))
    if evidence is not None:
        event = f"json_insert({event},'$[#]',json(:evidence))"
    updated = conn.execute(f"UPDATE recordings SET {CORRECTIONS}=json_insert({CORRECTIONS},'$[#]',{event}) WHERE id=:recording",
        dict(identity=identity, entry=entry, field=field, source=source, operation=operation, value=value,
             genre=genre_key, at=at, recording=recording,
             evidence=json.dumps(evidence, allow_nan=False))).rowcount
    if updated != 1:
        raise ValueError('Unknown recording for metadata history')
