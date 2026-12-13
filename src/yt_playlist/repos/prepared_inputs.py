"""Persist typed accepted content inputs independently of provider updates."""
import math
from yt_playlist.core.sql import in_placeholders
from yt_playlist.repos import vibe_model_queries, worker_settings


SCOPES = ('library', 'discovered')
AUDIO = ('bpm', 'danceability', 'mood_happy', 'mood_sad', 'mood_relaxed',
         'mood_acoustic', 'instrumental', 'loudness', 'dynamic_complexity', 'music_key', 'music_scale')
# Keep the persisted bit positions of the remaining fields.
AUDIO_BITS = dict(zip(AUDIO, (1, *(1 << i for i in range(2, 12)))))
FIELDS = tuple(field for scope in SCOPES for field in (
    scope + '_present', scope + '_genre', scope + '_year', scope + '_audio_fields',
    *(scope + '_' + audio for audio in AUDIO)))
COLUMNS = (*FIELDS, 'input_revision', 'digest', 'built_at')
RECORDING_WRITES = 'write_prepared_recording_inputs'
UNRESOLVED_WRITES = 'write_unresolved_preparation_inputs'


def flatten(payload):
    if not isinstance(payload, dict) or set(payload) != set(SCOPES):
        raise ValueError('Prepared inputs require explicit library and discovered cohorts')
    values = []
    for scope in SCOPES:
        features = payload[scope]
        if features is None:
            values.extend((0, None, None, 0, *(None for _ in AUDIO)))
            continue
        if not isinstance(features, dict) or set(features) != {'genre', 'year', 'audio'}:
            raise ValueError('Unsupported prepared input fields')
        audio = features['audio']
        if not isinstance(audio, dict) or set(audio) - set(AUDIO):
            raise ValueError('Unsupported prepared audio fields')
        if any(features[name] is not None and not isinstance(features[name], str) for name in ('genre', 'year')):
            raise ValueError('Prepared genre and year must be text or absent')
        for field, value in audio.items():
            if field in AUDIO[-2:]:
                if value is not None and not isinstance(value, str):
                    raise ValueError('Prepared musical key and scale must be text or absent')
            elif value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
                raise ValueError('Prepared audio measurements must be finite numbers or absent')
        mask = sum(AUDIO_BITS[field] for field in audio)
        values.extend((1, features['genre'], features['year'], mask, *(audio.get(field) for field in AUDIO)))
    return tuple(values)


def payload(row):
    result = {}
    for scope in SCOPES:
        result[scope] = ({'genre': row[scope + '_genre'], 'year': row[scope + '_year'],
                          'audio': {field: row[scope + '_' + field] for field, bit in AUDIO_BITS.items()
                                    if row[scope + '_audio_fields'] & bit}}
                         if row[scope + '_present'] else None)
    return result


def upsert(conn, key, inputs, digest, now, revision):
    upsert_values(conn, key, flatten(inputs), digest, now, revision, empty=not any(inputs.values()))


_UNSET = object()


def upsert_values(conn, key, fields, digest, now, revision, *, empty, notify=True,
                  owner_id=_UNSET, previous_digest=_UNSET):
    """Persist validated columns against their current relational owner."""
    values = (*fields, revision, digest, now)
    if owner_id is _UNSET:
        row = conn.execute('SELECT id FROM recordings WHERE identity_key=? AND redirect_recording_id IS NULL',
                           (key,)).fetchone()
        rid = row[0] if row else None
    else:
        rid = owner_id
    if previous_digest is _UNSET:
        prev_row = (conn.execute('SELECT digest FROM prepared_recording_inputs WHERE recording_id=?', (rid,)).fetchone()
                    if rid is not None else None)
        prev = prev_row[0] if prev_row else None
    else:
        prev = previous_digest
    columns = ','.join(COLUMNS)
    placeholders = in_placeholders(values)
    updates = ','.join(f'{column}=excluded.{column}' for column in COLUMNS)
    if rid is not None:
        if owner_id is not _UNSET and conn.execute(
            'SELECT 1 FROM recordings WHERE id=? AND redirect_recording_id IS NOT NULL',
            (rid,),
        ).fetchone():
            import sqlite3
            raise sqlite3.IntegrityError('Prepared input owner is retired')
        conn.execute(f'INSERT INTO prepared_recording_inputs(recording_id,{columns}) VALUES (?,{placeholders}) '
                     f'ON CONFLICT(recording_id) DO UPDATE SET {updates}', (rid, *values))
        # An admitted owner can replace its disposable accepted retraction.
        conn.execute("DELETE FROM prepared_recording_inputs WHERE raw_key=? AND reason='empty_retraction'", (key,))
    else:
        reason = ('empty_retraction' if empty else
                  'retired_owner' if conn.execute('SELECT 1 FROM recordings WHERE identity_key=?', (key,)).fetchone()
                  else 'missing_owner')
        conn.execute(f'INSERT INTO prepared_recording_inputs(raw_key,reason,{columns}) VALUES (?,?,{placeholders}) '
                     f'ON CONFLICT(raw_key) DO UPDATE SET reason=excluded.reason,{updates}', (key, reason, *values))
    group = bool(rid is not None and prev != digest)
    evidence = group and has_measurement(conn, rid)
    if notify:
        publish_changes(conn, group=group, evidence=evidence)
    return group, evidence


def has_measurement(conn, recording):
    return conn.execute('SELECT 1 FROM recording_vibes WHERE recording_id=? AND measurement_id IS NOT NULL LIMIT 1',
                        (recording,)).fetchone() is not None


def publish_changes(conn, *, group=False, evidence=False):
    """Publish the completed input operation, without gating useful worker results."""
    if not conn.in_transaction:
        raise RuntimeError('Prepared input publication requires the outer transaction')
    if group:
        worker_settings.increment(conn, 'group_input_serial')
    if evidence:
        vibe_model_queries.evidence_changed(conn)


def retire(conn, recordings, *, notify=True):
    recordings = tuple(dict.fromkeys(recordings))
    group = evidence = False
    from yt_playlist.core.sql import chunked
    for batch in chunked(recordings):
        marks = in_placeholders(batch)
        ids = [row[0] for row in conn.execute(
            f'SELECT recording_id FROM prepared_recording_inputs WHERE recording_id IN ({marks})', batch)]
        group |= bool(ids)
        evidence |= any(has_measurement(conn, recording) for recording in ids)
        conn.execute(f'DELETE FROM prepared_recording_inputs WHERE recording_id IN ({marks})', batch)
    if notify:
        publish_changes(conn, group=group, evidence=evidence)
    return group, evidence


def byte_bound(alias='p'):
    """Bound one decoded row, including text and dictionary overhead, in SQL."""
    text = [scope + '_' + field for scope in SCOPES for field in ('genre', 'year', *AUDIO[-2:])]
    return '4096+' + '+'.join(f'COALESCE(length(CAST({alias}.{field} AS BLOB))*4,0)' for field in text)
