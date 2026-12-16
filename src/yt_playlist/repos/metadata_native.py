"""Current native descriptive evidence and compact source provenance."""
from collections import OrderedDict
from yt_playlist.repos import vibe_model_queries
from yt_playlist.repos import acousticbrainz_projection, content_work, musical_source_queue

from yt_playlist.core.native_metadata_policy import (
    FIELDS,
    MAX_OBSERVATIONS,
    empty_tags_miss as _empty_tags_miss,
    fold_observations,
    hydrate_source_values as _hydrate_source_values,
    legacy_result_hash as _legacy_result_hash,
    profile_value as _profile_value,
    result_hash as _result_hash,
    source_key as _file_owner_key,
)


def retain_runtime_head(conn, source_id, head):
    conn.execute(
        'UPDATE rec_musical_sources SET accepted_run=?,accepted_at=?,accepted_hash=? WHERE id=?',
        (head['run_id'], head['accepted_at'], head['result_hash'], source_id),
    )


def runtime_head(conn, provider, scope, entity):
    return conn.execute(
        'SELECT accepted_run run_id,accepted_at,accepted_hash result_hash '
        'FROM rec_musical_sources WHERE provider=? AND scope=? AND entity_id=? AND accepted_run IS NOT NULL',
        (provider, scope, entity),
    ).fetchone()


def _resolve_source_row(conn, source):
    if isinstance(source, tuple) and len(source) == 3:
        provider, scope, entity = source
        row = conn.execute(
            'SELECT id,provider,scope,entity_id,revision FROM rec_musical_sources '
            'WHERE provider=? AND scope=? AND entity_id=?',
            (provider, scope, entity),
        ).fetchone()
    elif isinstance(source, int) and not isinstance(source, bool):
        row = conn.execute(
            'SELECT id,provider,scope,entity_id,revision FROM rec_musical_sources WHERE id=?',
            (source,),
        ).fetchone()
    else:
        raise ValueError('Musical source lookup requires an integer ID or (provider, scope, entity_id)')
    return row


def source_values(conn, source, max_bytes=256 * 1024, *, store=None):
    from yt_playlist.repos import metadata_runtime_files as files

    row = _resolve_source_row(conn, source)
    if row is None:
        return {}
    file_key = _file_owner_key(row['provider'], row['scope'], row['entity_id'])
    observations = files.read(conn, 'native', (file_key,), row['revision'], max_bytes=max_bytes)['observations']
    return _hydrate_source_values(observations, row['scope'], row['entity_id'])


def source_reference(conn, source, max_bytes=256 * 1024, *, store=None):
    """Capture exact immutable source references without opening delivery files."""
    from yt_playlist.repos import metadata_file_writes

    row = _resolve_source_row(conn, source)
    if row is None:
        file_key = _file_owner_key(*source) if isinstance(source, tuple) and len(source) == 3 else None
        return {'source_id': source if isinstance(source, int) else None, 'key': file_key, 'revision': None}
    file_key = _file_owner_key(row['provider'], row['scope'], row['entity_id'])
    reference = metadata_file_writes.reference(conn, 'native', (file_key,), row['revision'], store=store)
    return {
        'source_id': row['id'],
        'key': file_key,
        'revision': row['revision'],
        **({'file': reference} if reference else {}),
    }


def _record(conn, entry_id, provider, observations, *, run_id, now, recording_id):
    """One immutable delivery per provider run/input/source entity; caller owns rollback."""
    prepared, grouped = [], OrderedDict()
    for observation in observations:
        if len(prepared) == MAX_OBSERVATIONS:
            raise ValueError('Native metadata exceeds its observation budget')
        payload = observation.payload()
        if payload['field'] not in FIELDS:
            raise ValueError('Unsupported native metadata field')
        if payload['unit'] is not None and (not isinstance(payload['unit'], str)
                or not 0 < len(payload['unit'].encode()) <= 256):
            raise ValueError('Native metadata unit must be bounded text')
        group = grouped.setdefault((payload['scope'], payload['entity_id']), [])
        group.append(payload)
        prepared.append(payload)
    subject = conn.execute('SELECT video_id FROM track_sources WHERE id=? AND recording_id=?',
                           (entry_id, recording_id)).fetchone()
    if subject is None:
        raise ValueError('Native metadata input changed before capture')
    _record_runtime(conn, entry_id, provider, grouped, run_id=run_id, now=now, recording_id=recording_id)


def _record_runtime(conn, entry_id, provider, grouped, *, run_id, now, recording_id):
    from yt_playlist.repos import metadata_runtime_files as files
    from yt_playlist.repos import metadata_runtime as runtime

    runtime.reserve(conn)
    links_changed = False
    for (scope, entity), values in grouped.items():
        file_key = _file_owner_key(provider, scope, entity)
        source = conn.execute(
            'SELECT id,revision FROM rec_musical_sources WHERE provider=? AND scope=? AND entity_id=?',
            (provider, scope, entity),
        ).fetchone()
        if source is None and _empty_tags_miss(values):
            continue
        source_id = source['id'] if source else None
        previous = files.read(conn, 'native', (file_key,), source['revision']) if source else {}
        normalized = {payload['field']: _profile_value(payload) for payload in values}
        head = runtime_head(conn, provider, scope, entity)
        result_hash = _result_hash(values)
        replay = head is not None and head['run_id'] == run_id
        if replay:
            # XXX: legacy native profile_value hash fallback (#2628)
            changed_result = (head['result_hash'] not in (result_hash, _legacy_result_hash(values)) if head['result_hash'] is not None else
                any(previous.get('observations', {}).get(name) != value for name, value in normalized.items()))
            if changed_result:
                raise ValueError('A native metadata run cannot change its result')
        elif head is not None and now <= head['accepted_at']:
            # First accepted delivery wins a timestamp tie. Replays retain
            # their original capture time rather than renewing freshness.
            continue
        retained = fold_observations(previous, values, run_id, now)
        current = retained['observations']
        changed = not source or current != previous.get('observations', {}) or retained['history'] != previous.get('history', [])
        if changed:
            revision = source['revision'] + 1 if source else 1
            # The selected revision is the durable provenance record. Fold
            # replaced values into it before older file revisions are collected.
            field_sources, history = retained['field_sources'], retained['history']
            document = {'observations': current, 'field_sources': field_sources,
                        'entry_id': entry_id, 'recording_id': recording_id,
                        'provider': provider, 'run_id': run_id, 'at': now}
            if history:
                document['history'] = history
            if retained['attributions']:
                document['attributions'] = retained['attributions']
            files.publish(conn, 'native', (file_key,), revision, document)
            if source:
                # The new document contains the full history. A source can lose
                # its last recording link before the recording sweep reaches it.
                from yt_playlist.repos import metadata_file_writes
                previous_file = metadata_file_writes.reference(conn, 'native', (file_key,), source['revision'])
                conn.execute("UPDATE collection_file_writes SET selected=0 "
                             "WHERE kind='runtime-metadata' AND file_address=?", (previous_file[0],))
                conn.execute('UPDATE rec_musical_sources SET revision=? WHERE id=?', (revision, source_id))
            else:
                source_id = conn.execute(
                    'INSERT INTO rec_musical_sources(provider,scope,entity_id,revision) VALUES (?,?,?,?)',
                    (provider, scope, entity, revision),
                ).lastrowid
            if scope in ('recording', 'artist', 'release'):
                musical_source_queue.enqueue(conn, source_id, restart=True)
            else:
                conn.execute('UPDATE rec_musical_sources SET pending_position=NULL,pending_cursor=NULL,'
                             'last_queue_position=NULL WHERE id=?', (source_id,))
        if not replay:
            # This current admission watermark is independent of immutable
            # model inputs. Identical values create neither files nor work.
            retain_runtime_head(conn, source_id, {'run_id': run_id, 'accepted_at': now, 'result_hash': result_hash})
        links_changed |= replace_links(conn, recording_id, source_id, provider, scope, run_id)
    if links_changed:
        vibe_model_queries.evidence_changed(conn)
        content_work.for_recording(conn, recording_id)


def replace_links(conn, recording, source_id, provider, scope, run_id):
    """Replace this delivery's provider/scope links; caller publishes once."""
    existed = conn.execute('SELECT 1 FROM rec_musical_links WHERE source_id=? AND recording_id=?',
                           (source_id, recording)).fetchone() is not None
    removed = conn.execute('DELETE FROM rec_musical_links WHERE recording_id=? AND source_id<>? AND delivery_id<>? '
        'AND EXISTS (SELECT 1 FROM rec_musical_sources s WHERE s.id=rec_musical_links.source_id '
        'AND s.provider=? AND s.scope=?) RETURNING classifier_danceability',
        (recording, source_id, run_id, provider, scope)).fetchall()
    if any(row[0] is not None for row in removed):
        acousticbrainz_projection.clear(conn, (recording,))
    conn.execute('INSERT INTO rec_musical_links(source_id,recording_id,delivery_id) VALUES (?,?,?) '
        'ON CONFLICT(source_id,recording_id) DO UPDATE SET delivery_id=excluded.delivery_id '
        'WHERE delivery_id<>excluded.delivery_id', (source_id, recording, run_id))
    return bool(removed or not existed)


def record(conn, entry_id, provider, observations, *, run_id, now, recording_id):
    if not conn.in_transaction:
        raise RuntimeError('Native metadata admission needs an outer transaction')
    conn.execute('SAVEPOINT native_metadata_admission')
    try:
        _record(conn, entry_id, provider, observations, run_id=run_id, now=now, recording_id=recording_id)
    except BaseException:
        conn.execute('ROLLBACK TO native_metadata_admission')
        raise
    finally:
        conn.execute('RELEASE native_metadata_admission')
