"""Current metadata facts in SQL; alternatives and explanations in keyed JSON.

Provider evidence keeps its current data owner until explicit preparation.
The SQL owners below are bounded by current subjects/fields, not lookup count.
"""
import json
import time

from yt_playlist.repos import metadata_runtime_files as files
from yt_playlist.repos import genre_identity
from yt_playlist.repos import metadata_selections
from yt_playlist.repos import content_work
from yt_playlist.repos import runtime_metadata_choices as choices
from yt_playlist.core.catalog_identity import RECORDING_FIELDS
from yt_playlist.core.metadata_contract import ACTIVE, PROVIDER_FIELDS, Capture, clock
from yt_playlist.repos.metadata_runtime_state import runtime_active as active

from yt_playlist.core.metadata_values import RUNTIME_CODES as CODES, RUNTIME_FIELDS as FIELDS
from yt_playlist.repos.recommendation_invalidation import queue_refresh

CONFLICT_STATUS = ('unresolved', 'user_resolved', 'provider_converged')
CONFLICT_COLUMNS = ('runtime_id AS id,recording_id,entry_id,field,'
                    "CASE status WHEN 'user_resolved' THEN 1 WHEN 'provider_converged' THEN 2 ELSE 0 END AS status,"
                    'runtime_revision AS revision,updated_at')


def reserve(conn):
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    else:
        conn.execute('UPDATE settings SET value=value WHERE 0')


def next_identity(conn, table):
    return conn.execute('SELECT max(COALESCE((SELECT max(id) FROM '+table+'),0),'
        'COALESCE((SELECT seq FROM sqlite_sequence WHERE name=?),0))+1', (table,)).fetchone()[0]


def code(field):
    return CODES['mb_year' if field == 'year' else field]


def field_name(field):
    from yt_playlist.core import metadata_values
    field = 'mb_year' if field == 'year' else field
    metadata_values.scope(field)
    return field


def installed(conn):
    return conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='view' AND name='current_runtime_choices'").fetchone() is not None


def provider_id(conn, name, *, create=True):
    row = conn.execute('SELECT metadata_provider_id FROM enrichment_provider_config WHERE provider=?', (name,)).fetchone()
    if row and row[0] is not None:
        return row[0]
    if not create:
        return None
    if not isinstance(name, str) or not 0 < len(name.encode()) <= 256:
        raise ValueError('Invalid metadata provider')
    return conn.execute('INSERT INTO enrichment_provider_config(provider,metadata_provider_id) '
        'VALUES (?,(SELECT COALESCE(max(metadata_provider_id),0)+1 FROM enrichment_provider_config)) '
        'ON CONFLICT(provider) DO UPDATE SET metadata_provider_id=COALESCE(enrichment_provider_config.metadata_provider_id,'
        'excluded.metadata_provider_id) RETURNING metadata_provider_id', (name,)).fetchone()[0]


def field_expression(alias):
    return 'CASE '+alias+'.field '+ ' '.join(f"WHEN {index+1} THEN '{name}'" for index, name in enumerate(FIELDS))+' END'


def value_expression(alias, *, historical=False):
    if historical:
        genre = ('SELECT g.name FROM metadata_runtime_genres m JOIN genre_catalog g ON g.key=COALESCE('
                 '(SELECT genre_key FROM genre_redirects WHERE retired_key=m.genre_key),m.genre_key) '
                 f'WHERE m.id={alias}.genre_id')
    else:
        genre = ('SELECT g.name FROM genre_catalog g WHERE g.key=COALESCE('
                 f'(SELECT redirect_key FROM genre_catalog WHERE key={alias}.genre_key),{alias}.genre_key)')
    return (f'CASE {alias}.kind WHEN 4 THEN {alias}.number_value WHEN 5 THEN ({genre}) '
            f'ELSE {alias}.text_value END')


def selection_view(scope, *, relation='recording_metadata_selections'):
    name = 'recording_field_sources' if scope == 'recording' else 'item_field_sources'
    subject = scope + '_id'
    if relation == metadata_selections.VIEW:
        relation = metadata_selections.TABLE
    return (f'CREATE VIEW {name} AS SELECT s.{subject},s.field,p.provider AS source,NULL AS selected_at '
            f'FROM {relation} s JOIN enrichment_provider_config p '
            f'ON p.metadata_provider_id=s.runtime_provider_id WHERE s.{subject} IS NOT NULL')


def views(*, entry_owner='track_sources', selection_relation='recording_metadata_selections'):
    result = {}
    for scope, view in (('recording', 'recording_field_sources'), ('entry', 'item_field_sources')):
        result[view] = selection_view(scope, relation=selection_relation)
    result['enrichment_conflict'] = ('CREATE VIEW enrichment_conflict AS SELECT c.runtime_id AS id,e.id AS track_id,'
        "CASE c.field WHEN 'mb_year' THEN 'year' ELSE c.field END AS field,'[]' AS candidates,"
        "CASE c.status WHEN 'user_resolved' THEN 1 WHEN 'provider_converged' THEN 2 ELSE 0 END AS resolved,"
        'NULL AS resolved_value,c.updated_at,e.recording_id,e.video_id AS input_video_id,'
        "CASE WHEN c.recording_id IS NOT NULL THEN 'recording' ELSE 'item' END AS field_scope "
        f'FROM metadata_conflicts c JOIN {entry_owner} e ON e.id=c.entry_id OR e.recording_id=c.recording_id '
        'WHERE c.runtime_id IS NOT NULL')
    return result


def replace_views(conn, **layout):
    for name, sql in views(**layout).items():
        conn.execute('DROP VIEW '+name)
        conn.execute(sql)


def activate(conn):
    from yt_playlist.repos import source_metadata

    changed = not active(conn)
    replace_views(conn, entry_owner='track_sources', selection_relation=metadata_selections.VIEW)
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='metadata_deliveries'").fetchone() is not None:
        conn.execute("UPDATE settings SET value='1' WHERE key=?", (ACTIVE,))
    if changed:
        source_metadata.refresh_range(conn)


def copy_provider_answers(conn, previous_recording, target_recording):
    """Carry a verified recording's current answers to its surviving identity.

    Keep the original state and file on the redirected recording as provenance.
    A target answer already present remains authoritative for that provider.
    """
    from yt_playlist.core.metadata_file_contract import describe
    from yt_playlist.repos import metadata_file_writes

    if not conn.in_transaction:
        raise RuntimeError('Provider answer reassociation needs a writer transaction')
    port = files.RuntimeMetadataFiles(files.directory(conn))
    rows = conn.execute("SELECT provider,at FROM enrichment_provider_state WHERE recording_id=? "
                        "AND status<>'queued' ORDER BY provider", (previous_recording,)).fetchall()
    for row in rows:
        provider, at = row['provider'], float(row['at'])
        if conn.execute('SELECT 1 FROM enrichment_provider_state WHERE recording_id=? AND provider=?',
                        (target_recording, provider)).fetchone():
            continue
        identity = provider_id(conn, provider, create=False)
        if identity is None:
            raise ValueError('Provider answer has no retained provider identity')
        answer = files.read(conn, 'alternatives', (previous_recording, identity), at)
        record = describe('alternatives', (target_recording, identity), at, answer)
        record['file_id'] = metadata_file_writes.reserve(conn, record)
        with port.write_reserved([record]):
            conn.execute('INSERT INTO enrichment_provider_state '
                         '(recording_id,provider,cycle,at,status,failures,retry_at,error,queued) '
                         'SELECT ?,provider,cycle,at,status,failures,retry_at,error,queued '
                         'FROM enrichment_provider_state WHERE recording_id=? AND provider=?',
                         (target_recording, previous_recording, provider))
            conn.execute('INSERT OR IGNORE INTO enrichment_provider_outcomes '
                         '(recording_id,provider,position,completed_at,found,offered_genre) '
                         'SELECT ?,provider,position,completed_at,found,offered_genre '
                         'FROM enrichment_provider_outcomes WHERE recording_id=? AND provider=?',
                         (target_recording, previous_recording, provider))
            metadata_file_writes.complete(conn, record, kind='alternatives',
                                          owner=(target_recording, identity), revision=at)


def subject(conn, entry):
    row = conn.execute('SELECT recording_id,video_id FROM track_sources WHERE id=?', (entry,)).fetchone()
    if row is None:
        raise ValueError('Unknown metadata catalog input')
    return tuple(row)


def selected_source(conn, entry, field):
    recording, _ = subject(conn, entry)
    scope, identity = ('recording', recording) if field in RECORDING_FIELDS else ('entry', entry)
    view = 'recording_field_sources' if scope == 'recording' else 'item_field_sources'
    row = conn.execute(f'SELECT source FROM {view} WHERE {scope}_id=? AND field=?', (identity, field)).fetchone()
    return row[0] if row else None


def select(conn, entry, field, value, source, *, now=None, prepared=None, evidence=None, notify=True):
    from yt_playlist.core import metadata_values
    from yt_playlist.repos import catalog_metadata, genre_classifications, metadata_history
    if field not in CODES:
        raise ValueError('Unknown metadata field')
    if prepared is None:
        prepared = genre_identity.prepare_metadata_value(conn, field, value,
            unit=metadata_values.DEFAULT_UNIT.get(field) if value not in (None, '') else None)
    recording, _ = subject(conn, entry)
    if field in RECORDING_FIELDS:
        scope, identity = 'recording', recording
        if field == 'genre':
            genre_classifications.write_evidence(conn, 'recordings', recording, prepared)
        else:
            changed = conn.execute(f'UPDATE recordings SET {field}=? WHERE id=? AND {field} IS NOT ?',
                                   (value, recording, value)).rowcount
            if changed:
                catalog_metadata.refresh_recordings(conn, (recording,))
            from yt_playlist.repos.recommendation_invalidation import RECORDING_INPUTS
            if changed and field in RECORDING_INPUTS:
                content_work.for_recording(conn, recording)
                if notify:
                    queue_refresh(conn)
    else:
        scope, identity = 'entry', entry
        from yt_playlist.repos import track_sources
        track_sources.write_field(conn, entry, field, value, notify=notify)
    metadata_selections.save_runtime(conn, scope, identity, field, provider_id(conn, source))
    metadata_history.append(conn, entry, recording, field, source, 'select', value,
                            time.time() if now is None else now, genre_key=prepared.genre_key, evidence=evidence)


def choose(conn, entry, field, value=None, *, withdraw=False, source='user', now=None, expected_recording_id=None,
           _prepared=None, _invalidate=True, _identity=None, _revision=None):
    from yt_playlist.core import metadata_values
    from yt_playlist.repos import recording_metadata
    reserve(conn)
    recording, video = subject(conn, entry)
    if expected_recording_id is not None and recording != expected_recording_id:
        raise ValueError('Metadata decision input changed')
    at = time.time() if now is None else now
    prepared = (None if withdraw else _prepared if _prepared is not None else genre_identity.prepare_metadata_value(conn, field, value,
        unit=metadata_values.DEFAULT_UNIT.get(field) if value not in (None, '') else None))
    if withdraw:
        kind, text, number, genre = 0, None, None, None
    else:
        kind = {'null': 1, 'blank': 2, 'value': 4 if prepared.number is not None else 5 if prepared.genre_key else 3,
                'unresolved': 6}[prepared.kind]
        text, number, genre = prepared.text, prepared.number, prepared.genre_key
        if kind == 5:
            text = None
    previous = choices.head(conn, entry, code(field))
    if (_identity is not None or _revision is not None) and active(conn):
        raise ValueError('Explicit metadata revisions are only valid during preparation')
    revision = _revision if _revision is not None else previous['revision'] + 1 if previous else 1
    identity = (_identity if _identity is not None else previous['id'] if previous else
                choices.next_identity(conn))
    files.publish(conn, 'choices', (identity,), revision, {'entry_id':entry, 'recording_id':recording,
        'input_video_id':video, 'field':field, 'value':value, 'withdrawn':withdraw, 'source':source, 'at':at})
    choices.save(conn, entry, code(field), identity, provider_id(conn, source), revision, kind, text, number, genre)
    recording_metadata.audit_choice(conn, entry, recording, field, source,
                                  metadata_values.Value('withdrawn') if withdraw else prepared, at)
    if _invalidate:
        queue_refresh(conn)
        content_work.for_recording(conn, recording)
    return identity


def alternatives(conn, recording, provider, *, now=None):
    now = time.time() if now is None else now
    state = conn.execute("SELECT at FROM enrichment_provider_state WHERE recording_id=? AND provider=? AND status<>'queued'",
                         (recording, provider)).fetchone()
    identity = provider_id(conn, provider, create=False)
    if state is None or identity is None:
        return {}
    data = files.read(conn, 'alternatives', (recording, identity), float(state[0]), missing=True)
    return data or {}


def capture(conn, entry, provider, fields, *, run_id=None, now=None):
    from yt_playlist.core import metadata_values
    if not isinstance(fields, dict) or fields.keys() - set(PROVIDER_FIELDS):
        raise ValueError('Unsupported provider result fields')
    if not isinstance(provider, str) or not 0 < len(provider.encode()) <= 4096:
        raise ValueError('A provider result needs a bounded provider identity')
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip() or len(run_id.encode()) > 4096):
        raise ValueError('A provider result needs a bounded run identity')
    selected = {}
    for field, value in fields.items():
        name = 'mb_year' if field == 'year' else field
        if name not in CODES:
            continue
        if name in selected and json.dumps(selected[name], allow_nan=False) != json.dumps(value, allow_nan=False):
            raise ValueError('Provider result has contradictory field aliases')
        selected[name] = value
        genre_identity.prepare_metadata_value(conn, name, value,
            unit=metadata_values.DEFAULT_UNIT.get(name) if value not in (None, '') else None)
    recording, video = subject(conn, entry)
    from yt_playlist.core.evidence_ledger import canonical
    encoded = canonical(fields)
    if len(encoded) > files.MAX_BYTES-4096:
        raise ValueError('Provider result exceeds its byte budget')
    return Capture(entry, recording, video, provider, encoded, run_id, clock(now))


def validate_capture(conn, entry, provider, fields, captured, *, run_id=None):
    if captured is None:
        return
    recording, video = subject(conn, entry)
    if (not isinstance(captured, Capture)
            or (captured.entry, captured.recording, captured.video, captured.provider) != (entry, recording, video, provider)
            or any(name not in captured.fields or json.dumps(captured.fields[name], sort_keys=True, allow_nan=False)
                   != json.dumps(value, sort_keys=True, allow_nan=False) for name, value in fields.items())
            or run_id is not None and captured.run != run_id):
        raise ValueError('Provider result has a different captured input or fields')


def conflict(conn, entry, field):
    recording, _ = subject(conn,entry)
    return conn.execute(f'SELECT {CONFLICT_COLUMNS} FROM metadata_conflicts WHERE runtime_id IS NOT NULL AND field=? '
        'AND (entry_id=? OR recording_id=?) ORDER BY entry_id DESC LIMIT 1',
        ('mb_year' if field == 'year' else field, entry, recording)).fetchone()


def store_conflict(conn, entry, recording, field, scope, identity, status, revision, at):
    import sqlite3
    target_entry = None if scope == 'recording' else entry
    target_recording = recording if scope == 'recording' else None
    existing = conn.execute(
        'SELECT entry_id,recording_id,field_scope,field FROM metadata_conflicts WHERE runtime_id=?',
        (identity,),
    ).fetchone()
    if existing is not None and tuple(existing) != (target_entry, target_recording, scope, field):
        raise sqlite3.IntegrityError('Metadata conflict subject is immutable')
    conn.execute('INSERT INTO metadata_conflicts(entry_id,recording_id,field_scope,field,status,updated_at,runtime_id,'
                 'runtime_revision) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(runtime_id) DO UPDATE SET status=excluded.status,'
                 'runtime_revision=excluded.runtime_revision,updated_at=excluded.updated_at',
                 (target_entry, target_recording,
                  scope, field, CONFLICT_STATUS[status], at, identity, revision))


def conflict_details(conn, row, *, now=None):
    if row is None:
        return {'candidates': []}
    now = time.time() if now is None else now
    data = files.read(conn,'conflicts',(row['id'],),row['revision'])
    return data


def upsert_conflict(conn, entry, field, candidates, *, now=None, refreshed_providers=None):
    from yt_playlist.core import metadata_values
    from yt_playlist.core import enrichment_conflict_policy as policy
    now = time.time() if now is None else now
    field = 'mb_year' if field == 'year' else field
    metadata_values.scope(field)
    if not isinstance(candidates, (list, tuple)) or len(candidates) > 64:
        raise ValueError('Metadata conflict exceeds its candidate budget')
    for candidate in candidates:
        if not isinstance(candidate, dict) or not candidate.get('provider') or 'value' not in candidate:
            raise ValueError('A metadata candidate needs its provider and offered value')
        genre_identity.prepare_metadata_value(conn, field, candidate['value'],
            unit=metadata_values.DEFAULT_UNIT.get(field) if candidate['value'] not in (None, '') else None)
    recording, _ = subject(conn,entry)
    old = conflict(conn,entry,field)
    previous = conflict_details(conn,old,now=now)
    offered = {candidate['provider'] for candidate in candidates}
    retained = [candidate for candidate in previous.get('candidates',[])
                if candidate['provider'] not in offered]
    current = []
    for candidate in candidates:
        supplied = alternatives(conn, recording, candidate['provider'], now=now)
        at = candidate.get('at', supplied.get('at', now))
        current.append({'provider':candidate['provider'],'value':candidate['value'],'at':at})
    current += retained
    status = policy.refreshed_status(old['status'] if old else 0,
                                     previous.get('candidates', []), current)
    revision = old['revision']+1 if old else 1
    identity = old['id'] if old else next_identity(conn, 'metadata_conflicts')
    document = {'candidates': current}
    history = policy.candidate_history(previous.get('candidates', []), current,
                                       previous.get('history', ()))
    if history:
        document['history'] = history
    if previous.get('resolution') is not None:
        document['resolution'] = previous['resolution']
    files.publish(conn, 'conflicts', (identity,), revision, document)
    store_conflict(conn, entry, recording, field, metadata_values.scope(field), identity, status, revision, now)




