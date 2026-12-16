"""Convert installed metadata evidence to compact runtime owners before cutover.

The conversion reads old SQL and delivery files only here. It publishes current
answers, decisions, and unresolved offers with their terse history before the
old owners can be removed from the installed schema.
"""
import json
from itertools import groupby

from yt_playlist.repos import metadata_runtime_files
from yt_playlist.core.metadata_contract import ACTIVE
from yt_playlist.core.metadata_file_contract import describe, revision_key
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import metadata_file_writes, metadata_runtime
from yt_playlist.repos.worker_settings import read


def runtime_active(conn):
    """Report whether this connection reads post-cutover runtime metadata."""
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='metadata_deliveries'").fetchone() is None:
        return True
    return read(conn, ACTIVE) == '1'


NAME = 'metadata_runtime_cutover'
NATIVE_FORMAT = 'native-metadata-observations-1'
HISTORY_FIELDS = (
    'id', 'origin', 'entry_id', 'recording_id', 'input_video_id',
    'field_scope', 'field', 'value_kind', 'text_value', 'number_value',
    'genre_key', 'unit', 'resolution_reason', 'observed_at', 'provider',
    'legacy_source', 'source_run_id', 'delivery_key', 'legacy_reference',
    'derived_from_observation_id', 'hint_sources', 'legacy_owner',
    'legacy_id', 'legacy_position',
)


def decode_observation(row, body):
    """Read the installed native observation format during conversion only."""
    if row['legacy_finding_id'] is not None:
        if (not isinstance(body, dict) or body.get('format') != 'legacy-metadata-record-1'
                or body.get('owner') != 'metadata_findings'
                or body.get('row', {}).get('id') != row['legacy_finding_id']):
            raise ValueError('Native metadata original has a different owner')
        original = body['row']
        payload = {**json.loads(original['provenance_json']), 'field': original['field'],
                   'value': json.loads(original['value_json'])}
    else:
        if (not isinstance(body, dict) or body.get('format') != NATIVE_FORMAT
                or not isinstance(body.get('observations'), list)
                or not 0 <= row['position'] < len(body['observations'])):
            raise ValueError('Invalid native metadata delivery')
        payload = body['observations'][row['position']]
    if (not isinstance(payload, dict) or payload.get('schema') != 1 or payload.get('field') != row['field']
            or payload.get('kind') != row['kind'] or payload.get('unit') != row['unit']):
        raise ValueError('Native metadata reference differs from its delivery')
    return payload


def _post_cutover(conn):
    return any(
        row[1] == 'receipt_subkind'
        for row in conn.execute('PRAGMA main.table_xinfo(collection_file_writes)')
    )


def _publish(conn, port, kind, owner, revision, data):
    record = describe(kind, owner, revision, data)
    if _post_cutover(conn):
        record['file_id'] = metadata_file_writes.reserve(conn, record)
        with port.write_reserved([record]):
            metadata_file_writes.complete(conn, record, kind=kind, owner=owner, revision=revision)
        return
    mkey = json.dumps(list(owner), separators=(',', ':'), ensure_ascii=False)
    rev = revision_key(revision)
    subject = None if kind == 'native' else owner[0]
    record['file_id'] = conn.execute(
        'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status) '
        "VALUES ('runtime-metadata',json_array(?,?,?,?),?,?,'pending')",
        (kind, mkey, rev, subject, record['digest'], record['size']),
    ).lastrowid
    with port.write_reserved([record]):
        conn.execute(
            "UPDATE collection_file_writes SET file_status='ready' "
            "WHERE kind='runtime-metadata' AND file_address=? AND file_status='pending'",
            (record['file_id'],),
        )
        if kind == 'alternatives':
            conn.execute(
                "UPDATE collection_file_writes SET selected=0 WHERE kind='runtime-metadata' "
                "AND owner_id->>0='alternatives' AND metadata_owner_key=? AND selected=1 AND file_address<>?",
                (mkey, record['file_id']),
            )
        else:
            conn.execute(
                "UPDATE collection_file_writes SET selected=0 WHERE kind='runtime-metadata' "
                'AND owner_id->>0=? AND metadata_owner_key=? AND owner_id->>2=? AND selected=1',
                (kind, mkey, rev),
            )
        conn.execute(
            "UPDATE collection_file_writes SET selected=1 WHERE kind='runtime-metadata' AND file_address=?",
            (record['file_id'],),
        )


def _provider_states(conn, port):
    from yt_playlist.core.enrichment_state_policy import answer_history
    from . import legacy_metadata_attempts as metadata_attempts
    from . import legacy_provider_credit_fields as credit_fields

    rows = conn.execute("SELECT * FROM enrichment_provider_state WHERE status<>'queued' ORDER BY recording_id,provider").fetchall()
    for state in rows:
        recording, provider = state['recording_id'], state['provider']
        fields = metadata_attempts.state_fields(conn, recording, provider)
        attempts = conn.execute('SELECT a.id,a.at,d.input_entry_id,d.input_video_id '
                                'FROM provider_attempts a JOIN metadata_deliveries d ON d.id=a.delivery_id '
                                'WHERE a.recording_id=? AND a.provider=? ORDER BY a.at,a.id',
                                (recording, provider)).fetchall()
        prior = {}
        for attempt in attempts:
            offered = metadata_attempts.attempt_fields(conn, attempt['id'])
            prior = {'fields': offered, 'at': attempt['at'],
                     'history': answer_history(prior, offered)}
        # The last attempt is usually the state head. Count it once as the
        # current answer, while earlier attempts remain in compact history.
        history = (prior['history'] if prior and prior['at'] == state['at'] and prior['fields'] == fields
                   else answer_history(prior, fields) if prior else [])
        sources = conn.execute('SELECT f.field,d.input_entry_id,d.input_video_id,d.observed_at,d.id '
                               'FROM ' + credit_fields.STATE_SOURCE + ' f '
                               'JOIN metadata_deliveries d ON d.id=f.delivery_id '
                               'WHERE f.recording_id=? AND f.provider=? ORDER BY d.observed_at,d.id',
                               (recording, provider)).fetchall()
        # A same-cycle retry can retain fields from several input videos. Keep
        # each supplying input rather than assigning them all to the last one.
        inputs = {row['field']: [row['input_entry_id'], row['input_video_id']] for row in sources}
        head = next((row for row in reversed(attempts) if row['at'] == state['at']),
                    sources[-1] if sources else None)
        provider_id = metadata_runtime.provider_id(conn, provider)
        at = float(state['at'])
        if state['status'] == 'found' and not fields and not attempts and state['outcomes'] == '[]':
            # An installed success can outlive its old answer detail. Preserve
            # the known match instead of turning the new empty document into
            # evidence of a miss; the genre remains unknown.
            conn.execute('UPDATE enrichment_provider_state SET outcomes=? WHERE recording_id=? AND provider=?',
                         (json.dumps([[at, True, None]]), recording, provider))
        _publish(conn, port, 'alternatives', (recording, provider_id), at,
                 {'entry_id': head['input_entry_id'] if head else None, 'recording_id': recording,
                  'input_video_id': head['input_video_id'] if head else None,
                  'provider': provider, 'fields': fields, 'inputs': inputs, 'at': at, 'history': history})


def _conflicts(conn, port):
    from . import legacy_metadata_conflicts as metadata_conflicts
    from . import legacy_metadata_evidence as metadata_evidence
    from yt_playlist.core.metadata_values import RECORDING_FIELDS

    rows = conn.execute('SELECT * FROM metadata_conflicts WHERE runtime_id IS NULL ORDER BY id').fetchall()
    if not rows:
        return
    trigger = conn.execute("SELECT sql FROM sqlite_schema WHERE name='immutable_metadata_conflict_subject'").fetchone()[0]
    conn.execute('DROP TRIGGER immutable_metadata_conflict_subject')
    for row in rows:
        candidates = metadata_conflicts.candidates(conn, row['id'])
        offered = []
        for candidate in candidates:
            observation = conn.execute('SELECT observed_at FROM metadata_observations WHERE id=?',
                                       (candidate['observation_id'],)).fetchone()
            offered.append({'provider': candidate['provider'], 'value': candidate['value'],
                            'at': observation['observed_at']})
        selected_ids = {candidate['observation_id'] for candidate in candidates}
        subject_sql = 'o.recording_id=?' if row['recording_id'] is not None else 'o.entry_id=?'
        subject_id = row['recording_id'] if row['recording_id'] is not None else row['entry_id']
        history = []
        for prior in conn.execute('SELECT o.*,d.provider FROM metadata_observations o '
            'JOIN metadata_deliveries d ON d.id=o.delivery_id '
            f"WHERE {subject_sql} AND o.field=? AND o.origin='provider' ORDER BY o.observed_at,o.id",
            (subject_id, row['field'])).fetchall():
            if prior['id'] in selected_ids:
                continue
            value = metadata_evidence.value_from_row(prior)
            offered_value = None if value.kind == 'unresolved' else value.selected()
            item = next((item for item in history if item[:2] == [prior['provider'], offered_value]), None)
            if item is None:
                history.append([prior['provider'], offered_value, prior['observed_at'], prior['observed_at'], 1])
            else:
                item[3:5] = [prior['observed_at'], item[4] + 1]
        if _post_cutover(conn):
            identity = metadata_file_writes.next_conflict_id(conn)
        else:
            following = conn.execute(
                'SELECT max(COALESCE((SELECT max(id) FROM metadata_conflicts),0),'
                "COALESCE((SELECT seq FROM sqlite_sequence WHERE name='metadata_conflicts'),0))+1"
            ).fetchone()[0]
            pending = conn.execute(
                "SELECT max(owner_id->>3) FROM collection_file_writes WHERE kind='runtime-metadata' "
                "AND owner_id->>0='conflicts'"
            ).fetchone()[0]
            identity = max(following, (pending or 0) + 1)
        document = {'candidates': offered, **({'history': history} if history else {})}
        if row['selected_observation_id'] is not None:
            selected = conn.execute('SELECT o.*,COALESCE(d.provider,o.legacy_source) AS provider '
                'FROM metadata_observations o LEFT JOIN metadata_deliveries d ON d.id=o.delivery_id '
                'WHERE o.id=?', (row['selected_observation_id'],)).fetchone()
            if selected is None:
                raise ValueError('Resolved conflict has no retained decision')
            value = metadata_evidence.value_from_row(selected)
            document['resolution'] = [selected['provider'], value.selected(), row['updated_at']]
        _publish(conn, port, 'conflicts', (identity,), 1, document)
        scope = row['field_scope']
        entry, recording = row['entry_id'], row['recording_id']
        if scope == 'legacy_item':
            if row['field'] in RECORDING_FIELDS:
                recording = conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry,)).fetchone()[0]
                entry, scope = None, 'recording'
            else:
                scope = 'release' if row['field'] in ('mb_year', 'label') else 'item'
        conn.execute('UPDATE metadata_conflicts SET entry_id=?,recording_id=?,field_scope=?,runtime_id=?, '
                     'runtime_revision=1,candidate_positions=?,selected_observation_id=NULL, '
                     'legacy_record_id=NULL,legacy_resolution_reason=NULL WHERE id=?',
                     (entry, recording, scope, identity, '{}', row['id']))
    conn.execute(trigger)


def _native(conn, port):
    from yt_playlist.repos import metadata_native
    from . import legacy_metadata_delivery_storage as deliveries

    for source in conn.execute('SELECT source_key,provider,scope,entity_id,revision,selected_observations '
                               'FROM rec_musical_sources ORDER BY source_key').fetchall():
        key = source['source_key']
        selected = json.loads(source['selected_observations'])
        observations, origins, history = {}, {}, []
        latest = None
        for field, observation_id in selected.items():
            row = conn.execute('SELECT o.*,d.delivery_key,d.observed_at,d.input_entry_id,d.input_recording_id '
                               'FROM native_metadata_observations o JOIN metadata_deliveries d ON d.id=o.delivery_id '
                               'WHERE o.id=?', (observation_id,)).fetchone()
            if row is None:
                raise ValueError('Native source has a missing selected observation')
            payload = decode_observation(row, deliveries.response(conn, row['delivery_id']))
            observations[field] = metadata_native._profile_value(payload)
            origins[field] = [row['delivery_key'], row['observed_at']]
            if latest is None or (row['observed_at'] or 0, row['delivery_id']) > (latest['observed_at'] or 0, latest['delivery_id']):
                latest = row
        earlier = conn.execute('SELECT o.*,d.delivery_key,d.observed_at FROM native_metadata_observations o '
            'JOIN metadata_deliveries d ON d.id=o.delivery_id '
            'WHERE d.provider=? AND d.provider_entity_type=? AND d.provider_entity_id=? '
            'ORDER BY d.observed_at,o.id',
            (source['provider'], source['scope'], source['entity_id'])).fetchall()
        selected_ids = set(selected.values())
        for row in earlier:
            if row['id'] in selected_ids:
                continue
            payload = decode_observation(row, deliveries.response(conn, row['delivery_id']))
            key_parts = [payload['field'], payload['value'], payload['kind'], payload['unit']]
            prior = next((item for item in history if item[:4] == key_parts), None)
            if prior is None:
                history.append([*key_parts, row['delivery_key'], row['observed_at'],
                                row['delivery_key'], row['observed_at'], 1])
            else:
                prior[6:9] = [row['delivery_key'], row['observed_at'], prior[8] + 1]
        _publish(conn, port, 'native', (key,), source['revision'],
                 {'observations': observations, 'field_sources': origins, 'history': history,
                  'provider': source['provider'], 'run_id': latest['delivery_key'] if latest else None,
                  'at': latest['observed_at'] if latest else None,
                  'entry_id': latest['input_entry_id'] if latest else None,
                  'recording_id': latest['input_recording_id'] if latest else None})
        if latest and latest['observed_at'] is not None:
            conn.execute('UPDATE rec_musical_sources SET accepted_run=?,accepted_at=? WHERE source_key=?',
                         (latest['delivery_key'], latest['observed_at'], key))


def native_extra_scopes(conn, port=None):
    """Retain old native observations without an existing model input source.

    These observations were not selected into rec_musical_sources by the old
    pipeline, but they remain user metadata and must survive table removal.
    This also runs after an installed 274 conversion, before schema cleanup.
    """
    from yt_playlist.core.native_metadata_policy import profile_value, provenance_update, source_key
    from yt_playlist.repos import metadata_native
    from . import legacy_metadata_delivery_storage as deliveries
    if port is None:
        port = metadata_runtime_files.RuntimeMetadataFiles(metadata_runtime_files.directory(conn))
    rows = conn.execute('SELECT o.*,d.provider,d.provider_entity_type,d.provider_entity_id,'
        'd.delivery_key,d.observed_at,d.input_entry_id,d.input_recording_id '
        'FROM native_metadata_observations o JOIN metadata_deliveries d ON d.id=o.delivery_id '
        'ORDER BY d.provider,d.provider_entity_type,d.provider_entity_id,d.observed_at,o.id')
    for identity, group in groupby(rows, key=lambda row: (
            row['provider'], row['provider_entity_type'], row['provider_entity_id'])):
        provider, scope, entity = identity
        key = source_key(provider, scope, entity)
        if conn.execute('SELECT 1 FROM rec_musical_sources WHERE source_key=?', (key,)).fetchone():
            continue
        previous = {'observations': {}, 'field_sources': {}, 'history': []}
        links, last = {}, None
        for row in group:
            payload = decode_observation(row, deliveries.response(conn, row['delivery_id']))
            value = profile_value(payload)
            current = {**previous['observations'], payload['field']: value}
            field_sources, history = provenance_update(previous, current, row['delivery_key'], row['observed_at'])
            previous = {'observations': current, 'field_sources': field_sources, 'history': history}
            if row['input_recording_id'] is not None:
                links[row['input_recording_id']] = row['delivery_key']
            last = row
        if last is None:
            continue
        _publish(conn, port, 'native', (key,), 1, {**previous, 'provider': provider,
            'run_id': last['delivery_key'], 'at': last['observed_at'],
            'entry_id': last['input_entry_id'], 'recording_id': last['input_recording_id']})
        conn.execute('INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id,revision) '
                     'VALUES (?,?,?,?,1)', (key, provider, scope, entity))
        conn.execute('UPDATE rec_musical_sources SET pending_position=NULL,pending_cursor=NULL,'
                     'last_queue_position=NULL WHERE source_key=?', (key,))
        for recording, run_id in links.items():
            conn.execute('INSERT INTO rec_musical_links(source_key,recording_id,delivery_id) VALUES (?,?,?) '
                         'ON CONFLICT(source_key,recording_id) DO NOTHING', (key, recording, run_id))


def archive_history(conn):
    """Keep terse provenance for every old evidence row before deleting its table.

    Current answers and conflicts have separate serving documents. This archive
    retains historical offers, including imported and unselected observations,
    without retaining the large original response bodies.
    """
    port = metadata_runtime_files.RuntimeMetadataFiles(metadata_runtime_files.directory(conn))
    records = conn.execute('SELECT o.*,d.provider,d.delivery_key FROM metadata_observations o '
        'LEFT JOIN metadata_deliveries d ON d.id=o.delivery_id ORDER BY o.id')
    batch, number = [], 0

    def publish():
        nonlocal batch, number
        if batch:
            number += 1
            _publish(conn, port, 'history', (number,), 1,
                     {'columns': HISTORY_FIELDS, 'rows': batch})
            batch = []

    for row in records:
        # The fixed field order is the file format. Source identity and value
        # survive; large provider response bodies do not.
        batch.append([json.loads(row[name]) if name == 'hint_sources' else row[name]
                      for name in HISTORY_FIELDS])
        if len(batch) == 32:
            publish()
    publish()


def _legacy_selection_projection(scope):
    details = ('observation_id', 'attribution_status', 'legacy_source', 'selected_at', 'runtime_provider_id')
    columns = ','.join(f"selection.value->>'$[{index}]' AS {column}" for index, column in enumerate(details))
    recording, entry = ('subject.id', 'NULL') if scope == 'recording' else ('NULL', 'subject.id')
    owner = 'recordings' if scope == 'recording' else 'track_sources'
    return (
        f'SELECT {recording} AS recording_id,{entry} AS entry_id,selection.key AS field,{columns} '
        f'FROM {owner} subject CROSS JOIN json_each(subject.metadata_selections) selection'
    )


def predecessor_runtime_views():
    views = {}
    for scope, name in (('recording', 'recording_field_sources'), ('entry', 'item_field_sources')):
        subject = scope + '_id'
        proj = _legacy_selection_projection(scope)
        views[name] = (
            f'CREATE VIEW {name} AS SELECT s.{subject},s.field,p.provider AS source,NULL AS selected_at '
            f'FROM ({proj}) s JOIN enrichment_provider_config p '
            f'ON p.metadata_provider_id=s.runtime_provider_id WHERE s.{subject} IS NOT NULL'
        )
    views['enrichment_conflict'] = (
        'CREATE VIEW enrichment_conflict AS SELECT c.runtime_id AS id,e.id AS track_id,'
        "CASE c.field WHEN 'mb_year' THEN 'year' ELSE c.field END AS field,'[]' AS candidates,"
        "CASE c.status WHEN 'user_resolved' THEN 1 WHEN 'provider_converged' THEN 2 ELSE 0 END AS resolved,"
        'NULL AS resolved_value,c.updated_at,e.recording_id,e.video_id AS input_video_id,'
        "CASE WHEN c.recording_id IS NOT NULL THEN 'recording' ELSE 'item' END AS field_scope "
        'FROM metadata_conflicts c JOIN track_sources e ON e.id=c.entry_id OR e.recording_id=c.recording_id '
        'WHERE c.runtime_id IS NOT NULL'
    )
    return views


def _selected_sources(conn):
    for scope in ('recording', 'entry'):
        owner = 'recordings' if scope == 'recording' else 'track_sources'
        source_rows = conn.execute('SELECT s.' + scope + '_id AS identity,s.field,'
            'COALESCE(d.provider,o.legacy_source,s.legacy_source) AS source '
            f'FROM ({_legacy_selection_projection(scope)}) s '
            'LEFT JOIN metadata_observations o ON o.id=s.observation_id '
            'LEFT JOIN metadata_deliveries d ON d.id=o.delivery_id '
            'WHERE s.attribution_status IS NOT NULL').fetchall()
        for row in source_rows:
            source = row['source'] or 'unknown'
            provider_id = metadata_runtime.provider_id(conn, source)
            conn.execute(f'UPDATE {owner} SET metadata_selections=json_set(metadata_selections,?,json_array('
                         'NULL,NULL,NULL,NULL,?)) WHERE id=?',
                         ('$.' + row['field'], provider_id, row['identity']))


def _legacy_save_choice(conn, entry_id, field_code, identity, provider, revision, kind, text, number, genre):
    from yt_playlist.repos import track_sources, worker_settings
    path = f'$.{field_code}'
    conn.execute(
        '''UPDATE track_sources SET runtime_metadata_choices=json_set(runtime_metadata_choices,?,json_array(
        COALESCE((runtime_metadata_choices->?)->>0,?),?,?,?,?,
        CASE typeof(?) WHEN 'real' THEN json(printf('%!.26g',?)) ELSE ? END,?)) WHERE id=?''',
        (path, path, identity, provider, revision, kind, text, number, number, number, genre, entry_id),
    )
    row = conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry_id,)).fetchone()
    if row:
        track_sources.refresh_projection(conn, (row[0],))
    serial_key = 'metadata_choice_id_high_water'
    latest = int(worker_settings.read(conn, serial_key, '0'))
    if identity > latest:
        conn.execute(
            'INSERT INTO settings(key,value) VALUES (?,?) '
            'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            (serial_key, str(identity)),
        )


def _next_legacy_choice_identity(conn):
    from yt_playlist.repos import worker_settings

    serial_key = 'metadata_choice_id_high_water'
    latest = int(worker_settings.read(conn, serial_key, '0'))
    identity = latest + 1
    conn.execute(
        'INSERT INTO settings(key,value) VALUES (?,?) '
        'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        (serial_key, str(identity)),
    )
    return identity


def _choices(conn, port):
    rows = conn.execute("SELECT * FROM metadata_observations WHERE origin IN ('user','legacy_choice') "
                        'AND entry_id IS NOT NULL ORDER BY entry_id,field,observed_at,id').fetchall()
    groups = {}
    for row in rows:
        groups.setdefault((row['entry_id'], row['field']), []).append(row)
    for (entry_id, field), observations in groups.items():
        active = conn.execute('SELECT choice_observations->>? FROM track_sources WHERE id=?',
                              (field, entry_id)).fetchone()[0]
        head = next((row for row in observations if active is not None and row['id'] == int(active)), None)
        if active is not None and head is None:
            raise ValueError('Current metadata choice has no retained observation')
        ordered = ([row for row in observations if row['id'] != head['id']] + [head]
                   if head is not None else observations)
        identity = _next_legacy_choice_identity(conn)
        for revision, row in enumerate(ordered, 1):
            value = row['number_value'] if row['number_value'] is not None else row['text_value']
            withdrawn = row['value_kind'] == 'withdrawn'
            source = row['legacy_source'] or 'user'
            _publish(conn, port, 'choices', (identity,), revision,
                     {'entry_id': entry_id, 'recording_id': row['recording_id'],
                      'input_video_id': row['input_video_id'], 'field': field,
                      'value': None if withdrawn else value, 'withdrawn': withdrawn,
                      'source': source, 'at': row['observed_at']})
        if head is None:
            # A withdrawn old choice has no current pointer, but its choices
            # still need a runtime head so collection retains the history.
            _publish(conn, port, 'choices', (identity,), len(ordered) + 1,
                     {'entry_id': entry_id, 'field': field, 'value': None,
                      'withdrawn': True, 'source': 'user', 'at': ordered[-1]['observed_at']})
            revision, kind, source, text, number, genre = len(ordered) + 1, 0, 'user', None, None, None
        else:
            revision = len(ordered)
            kind = {'withdrawn': 0, 'null': 1, 'blank': 2, 'value':
                    4 if head['number_value'] is not None else 5 if head['genre_key'] is not None else 3,
                    'unresolved': 6}[head['value_kind']]
            source = head['legacy_source'] or 'user'
            text = head['text_value'] if kind not in (0, 1, 5) else None
            number, genre = head['number_value'], head['genre_key']
        _legacy_save_choice(conn, entry_id, metadata_runtime.code(field), identity,
            metadata_runtime.provider_id(conn, source), revision, kind, text, number, genre)


def convert(conn):
    """Publish all selected old facts before switching readers to runtime files."""
    if runtime_active(conn):
        return
    from yt_playlist.repos import source_metadata
    port = metadata_runtime_files.RuntimeMetadataFiles(metadata_runtime_files.directory(conn))
    _provider_states(conn, port)
    _conflicts(conn, port)
    _choices(conn, port)
    _selected_sources(conn)
    _native(conn, port)
    native_extra_scopes(conn, port)
    for name, sql in predecessor_runtime_views().items():
        conn.execute('DROP VIEW ' + name)
        conn.execute(sql)
    conn.execute("UPDATE settings SET value='1' WHERE key=?", (ACTIVE,))
    source_metadata.refresh_range(conn)


def install(conn, _context):
    convert(conn)


def validate(conn):
    if not runtime_active(conn):
        raise MigrationError('Metadata runtime cutover did not finish')
