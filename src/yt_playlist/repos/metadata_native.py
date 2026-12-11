"""Current native descriptive evidence and compact source provenance."""
from collections import OrderedDict
import json

from yt_playlist.core.native_metadata_policy import (FIELDS, MAX_OBSERVATIONS,
                                     profile_value as _profile_value, result_hash as _result_hash,
                                     fold_observations)

def retain_runtime_head(conn, key, head):
    conn.execute('UPDATE rec_musical_sources SET accepted_run=?,accepted_at=?,accepted_hash=? WHERE source_key=?',
                 (head['run_id'], head['accepted_at'], head['result_hash'], key))


def runtime_head(conn, key):
    return conn.execute('SELECT accepted_run run_id,accepted_at,accepted_hash result_hash '
                        'FROM rec_musical_sources WHERE source_key=? AND accepted_run IS NOT NULL', (key,)).fetchone()


def source_values(conn, source_key, max_bytes=256 * 1024, *, store=None):
    from yt_playlist.repos import metadata_runtime_files as files
    row = conn.execute('SELECT revision FROM rec_musical_sources WHERE source_key=?', (source_key,)).fetchone()
    if row is None:
        return {}
    return files.read(conn, 'native', (source_key,), row[0], max_bytes=max_bytes)['observations']


def source_reference(conn, source_key, max_bytes=256 * 1024, *, store=None):
    """Capture exact immutable source references without opening delivery files."""
    from yt_playlist.repos import metadata_file_writes
    row = conn.execute('SELECT revision FROM rec_musical_sources WHERE source_key=?', (source_key,)).fetchone()
    reference = metadata_file_writes.reference(conn, 'native', (source_key,), row[0], store=store) if row else None
    return {'key': source_key, 'revision': row[0] if row else None, **({'file': reference} if reference else {})}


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
    for (scope, entity), values in grouped.items():
        key = json.dumps([provider, scope, entity], separators=(',', ':'), ensure_ascii=False)
        source = conn.execute('SELECT revision FROM rec_musical_sources WHERE source_key=?', (key,)).fetchone()
        previous = files.read(conn, 'native', (key,), source[0]) if source else {}
        normalized = {payload['field']: _profile_value(payload) for payload in values}
        head = runtime_head(conn, key)
        result_hash = _result_hash(values)
        replay = head is not None and head['run_id'] == run_id
        if replay:
            changed_result = (head['result_hash'] != result_hash if head['result_hash'] is not None else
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
            revision = source[0] + 1 if source else 1
            # The selected revision is the durable provenance record. Fold
            # replaced values into it before older file revisions are collected.
            field_sources, history = retained['field_sources'], retained['history']
            files.publish(conn, 'native', (key,), revision, {'observations': current, 'raw': values,
                'field_sources': field_sources, 'history': history, 'entry_id': entry_id,
                'recording_id': recording_id, 'provider': provider, 'run_id': run_id, 'at': now})
            if source:
                conn.execute('UPDATE rec_musical_sources SET revision=? WHERE source_key=?', (revision, key))
            else:
                conn.execute('INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id,revision) VALUES (?,?,?,?,?)',
                             (key, provider, scope, entity, revision))
            if scope not in ('recording', 'artist', 'release'):
                conn.execute('UPDATE rec_musical_sources SET pending_position=NULL,pending_cursor=NULL,'
                             'last_queue_position=NULL WHERE source_key=?', (key,))
        if not replay:
            # This current admission watermark is independent of immutable
            # model inputs. Identical values create neither files nor work.
            retain_runtime_head(conn, key, {'run_id': run_id, 'accepted_at': now, 'result_hash': result_hash})
        conn.execute('DELETE FROM rec_musical_links WHERE recording_id=? AND source_key<>? AND delivery_id<>? '
            'AND EXISTS (SELECT 1 FROM rec_musical_sources s WHERE s.source_key=rec_musical_links.source_key '
            'AND s.provider=? AND s.scope=?)', (recording_id, key, run_id, provider, scope))
        conn.execute('INSERT INTO rec_musical_links(source_key,recording_id,delivery_id) VALUES (?,?,?) '
            'ON CONFLICT(source_key,recording_id) DO UPDATE SET delivery_id=excluded.delivery_id '
            'WHERE delivery_id<>excluded.delivery_id', (key, recording_id, run_id))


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
