"""Finite metadata evidence admission and explicit current selection ownership.

The existing catalog retains its typed columns. These helpers do not turn
native provider documents into arbitrary attributes or change provider policy.
"""
from collections.abc import Mapping
from contextlib import contextmanager
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core import metadata_values as values
from yt_playlist.repos import genre_identity, metadata_selections
from . import legacy_metadata_choice_selections as metadata_choice_selections
from yt_playlist.core.metadata_contract import clock as _clock


def available(conn):
    from .metadata_runtime_cutover import runtime_active
    if runtime_active(conn):
        return False
    return conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='metadata_observations'").fetchone() is not None


@contextmanager
def _atomic(conn):
    if not conn.in_transaction:
        raise RuntimeError('Metadata evidence mutation needs an outer transaction')
    conn.execute('SAVEPOINT metadata_evidence_mutation')
    try:
        yield
    except BaseException:
        conn.execute('ROLLBACK TO metadata_evidence_mutation')
        raise
    finally:
        conn.execute('RELEASE metadata_evidence_mutation')


def value_from_row(row):
    return values.Value(*(row[name] for name in ('value_kind', 'text_value', 'number_value', 'genre_key', 'unit', 'resolution_reason')))


def record_provider(conn, delivery_id, fields, *, units=None, source_run_id=None):
    """Return field-to-observation IDs for one concrete catalog delivery."""
    if not isinstance(fields, Mapping) or len(fields) > len(values.RECORDING_FIELDS) + len(values.ITEM_FIELDS):
        raise ValueError('Metadata evidence exceeds its finite field budget')
    if source_run_id is not None and (not isinstance(source_run_id, str) or not 0 < len(source_run_id.encode()) <= 4096):
        raise ValueError('Metadata run identity must be bounded text')
    units = units or {}
    if not isinstance(units, Mapping) or units.keys() - fields.keys():
        raise ValueError('Metadata units must belong to the supplied fields')
    prepared = {field: genre_identity.prepare_metadata_value(conn, field, value, unit=units.get(field))
                for field, value in fields.items()}
    return record_prepared(conn, delivery_id, prepared, source_run_id=source_run_id)


def record_prepared(conn, delivery_id, prepared, *, source_run_id=None):
    """Persist validated values with their delivery and idempotency constraints."""
    result = {}
    with _atomic(conn):
        delivery = conn.execute('SELECT input_entry_id,input_recording_id,input_video_id,observed_at '
                                'FROM metadata_deliveries WHERE id=?', (delivery_id,)).fetchone()
        if delivery is None or delivery['input_entry_id'] is None or delivery['observed_at'] is None:
            raise ValueError('Catalog metadata requires a concrete timed input delivery')
        for field, value in prepared.items():
            row = conn.execute("SELECT * FROM metadata_observations WHERE delivery_id=? AND field=? "
                               "AND field_scope=? AND origin='provider'", (delivery_id, field, values.scope(field))).fetchone()
            if row:
                captured = value_from_row(row)
                if ((captured.kind, captured.text, captured.number, captured.unit) != (value.kind, value.text, value.number, value.unit)
                        or source_run_id is not None and row['source_run_id'] != source_run_id):
                    raise sqlite3.IntegrityError('A metadata delivery cannot change its field evidence')
                result[field] = row['id']
            else:
                result[field] = conn.execute('INSERT INTO metadata_observations(delivery_id,entry_id,recording_id,'
                    'input_video_id,field_scope,field,value_kind,text_value,number_value,genre_key,unit,resolution_reason,'
                    "observed_at,source_run_id,origin) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'provider')",
                    (delivery_id, *tuple(delivery)[:3], values.scope(field), field, value.kind, value.text,
                     value.number, value.genre_key, value.unit, value.resolution_reason, delivery['observed_at'], source_run_id)).lastrowid
    return result


def _legacy_save_evidence(conn, scope, identity, field, observation_id, source, selected_at):
    owner = 'recordings' if scope == 'recording' else 'track_sources'
    path = '$.' + field
    status = 'evidenced' if observation_id is not None else 'legacy_unresolved'
    return conn.execute(
        f'''UPDATE {owner} SET metadata_selections=json_set(metadata_selections,?,json_array(?,?,?,
        json(CASE WHEN ? IS NOT NULL THEN printf('%!.26g',?) END),metadata_selections->>?)) WHERE id=?
        AND ((metadata_selections->>?) IS NOT ? OR (metadata_selections->>?) IS NOT ?
             OR (metadata_selections->>?) IS NOT ?)''',
        (path, observation_id, status, source, selected_at, selected_at, path + '[4]', identity,
         path + '[0]', observation_id, path + '[1]', status, path + '[2]', source),
    ).rowcount == 1


def _legacy_append_history(conn, entry, recording, field, source, operation, value, at, *, genre_key=None):
    import json
    from yt_playlist.repos import worker_settings
    serial_key = 'metadata_history_high_water'
    identity = int(worker_settings.read(conn, serial_key, '0')) + 1
    conn.execute(
        'INSERT INTO settings(key,value) VALUES (?,?) '
        'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        (serial_key, str(identity)),
    )
    encoded_val = int(value) if isinstance(value, bool) else (
        {'hex': value.hex().upper()} if isinstance(value, bytes) else value
    )
    event = [identity, entry, field, source, operation, encoded_val, genre_key, at]
    if operation == 'select':
        raw = conn.execute('SELECT metadata_provider_history FROM recordings WHERE id=?', (recording,)).fetchone()[0]
        events = [ev for ev in json.loads(raw) if not (ev[1] == entry and ev[2] == field)]
        events.append(event)
        conn.execute(
            'UPDATE recordings SET metadata_provider_history=? WHERE id=?',
            (json.dumps(events, allow_nan=False, separators=(',', ':')), recording),
        )
        return
    conn.execute(
        'UPDATE track_sources SET metadata_corrected_fields=json_patch(metadata_corrected_fields,json_object(?,1)) '
        'WHERE id=? AND (metadata_corrected_fields->>?) IS NULL',
        (field, entry, field),
    )
    conn.execute(
        "UPDATE recordings SET metadata_corrections=json_insert(metadata_corrections,'$[#]',json(?)) WHERE id=?",
        (json.dumps(event, allow_nan=False, separators=(',', ':')), recording),
    )


def select(conn, entry_id, field, observation_id, *, now=None):
    """Change a typed base value and its exact lineage together."""
    expected_scope, now = values.scope(field), _clock(now)
    with _atomic(conn):
        subject = conn.execute('SELECT recording_id,video_id FROM track_sources WHERE id=?', (entry_id,)).fetchone()
        row = conn.execute('SELECT o.*,COALESCE(d.provider,o.legacy_source) AS provider '
                           'FROM metadata_observations o LEFT JOIN metadata_deliveries d ON d.id=o.delivery_id '
                           'WHERE o.id=?', (observation_id,)).fetchone()
        if (subject is None or row is None or row['field'] != field or row['field_scope'] != expected_scope
                or row['recording_id'] != subject['recording_id']
                or expected_scope != 'recording' and row['entry_id'] != entry_id
                or row['origin'] in ('user', 'legacy_choice')):
            raise ValueError('Metadata selection has a different subject, field or scope')
        value = value_from_row(row).selected()
        if field in values.RECORDING_FIELDS:
            scope, identity = 'recording', subject['recording_id']
            if field == 'genre':
                from yt_playlist.repos import genre_classifications
                genre_classifications.write_evidence(conn, 'recordings', identity, value_from_row(row))
            else:
                conn.execute(f'UPDATE recordings SET {field}=? WHERE id=? AND {field} IS NOT ?', (value, identity, value))
        else:
            scope, identity = 'entry', entry_id
            from yt_playlist.repos import track_sources
            track_sources.write_field(conn, entry_id, field, value)
        if _legacy_save_evidence(conn, scope, identity, field, observation_id, None, now):
            _legacy_append_history(
                conn, entry_id, subject['recording_id'], field,
                row['provider'] or 'legacy_unknown', 'select', value, now,
                genre_key=row['genre_key'],
            )


def choose(conn, entry_id, field, value=None, *, withdraw=False, source='user', now=None, expected_recording_id=None):
    """Retain every explicit decision, including null, blank and withdrawal."""
    from .metadata_runtime_cutover import runtime_active
    from yt_playlist.repos import metadata_runtime
    from yt_playlist.repos import recording_metadata
    if runtime_active(conn):
        return metadata_runtime.choose(conn, entry_id, field, value, withdraw=withdraw, source=source,
                                       now=now, expected_recording_id=expected_recording_id)
    now, scope = _clock(now), values.scope(field)
    if type(withdraw) is not bool or not isinstance(source, str) or not source:
        raise ValueError('Invalid metadata choice operation or source')
    prepared = values.Value('withdrawn') if withdraw else genre_identity.prepare_metadata_value(
        conn, field, value, unit=values.DEFAULT_UNIT.get(field) if value not in (None, '') else None)
    with _atomic(conn):
        subject = conn.execute('SELECT recording_id,video_id FROM track_sources WHERE id=?', (entry_id,)).fetchone()
        if subject is None or expected_recording_id is not None and subject['recording_id'] != expected_recording_id:
            raise ValueError('Metadata decision input changed before capture')
        observation = conn.execute('INSERT INTO metadata_observations(entry_id,recording_id,input_video_id,'
            'field_scope,field,value_kind,text_value,number_value,genre_key,unit,resolution_reason,observed_at,origin,legacy_source) '
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'user',?)", (entry_id, *tuple(subject), scope, field, prepared.kind,
             prepared.text, prepared.number, prepared.genre_key, prepared.unit, prepared.resolution_reason, now, source)).lastrowid
        metadata_choice_selections.select(conn, entry_id, field, observation)
        if prepared.kind != 'withdrawn':
            operation = 'resolve' if source == 'conflict_resolution' else 'edit'
            chosen_val = prepared.number if prepared.number is not None else prepared.text
            _legacy_append_history(
                conn, entry_id, subject['recording_id'], field, source, operation, chosen_val, now,
                genre_key=prepared.genre_key,
            )
        else:
            _legacy_append_history(
                conn, entry_id, subject['recording_id'], field, source, 'reset', None, now,
            )
    return observation


def effective(conn, entry_id, field):
    """Use a retained explicit choice, or the current typed base after withdrawal."""
    from .metadata_runtime_cutover import runtime_active
    from yt_playlist.repos import metadata_runtime
    if runtime_active(conn):
        if field not in metadata_runtime.CODES:
            raise ValueError('Unknown metadata field')
        row = conn.execute(f'SELECT {field} FROM catalog_tracks WHERE id=?', (entry_id,)).fetchone()
        if row is None:
            raise ValueError('Unknown catalog entry')
        return row[0]
    values.scope(field)
    row = metadata_choice_selections.get(conn, entry_id, field)
    if row is not None and row['value_kind'] != 'withdrawn':
        if field == 'genre':
            from yt_playlist.repos.genre_classifications import selected_label
            return selected_label(conn, value_from_row(row))
        return value_from_row(row).selected()
    if field in values.RECORDING_FIELDS:
        from yt_playlist.repos import genre_contract
        expression = genre_contract.expression('r') if field == 'genre' else f'r.{field}'
        row = conn.execute(f'SELECT {expression} FROM track_sources e JOIN recordings r ON r.id=e.recording_id '
                           'WHERE e.id=?', (entry_id,)).fetchone()
    else:
        row = conn.execute(f'SELECT {field} FROM track_sources WHERE id=?', (entry_id,)).fetchone()
    if row is None:
        raise ValueError('Unknown catalog entry')
    return row[0]
