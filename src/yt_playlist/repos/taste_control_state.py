"""Retained taste controls and comparisons, separate from disposable preparation."""
import json
import uuid

from yt_playlist.repos import catalog_keys as catalog, genre_identity
from . import taste_axes
from yt_playlist.repos import collection_recovery_epoch
from yt_playlist.repos.state_document_files import TASTE

from yt_playlist.core.taste_settings import CHECKPOINT, BASELINE, STATE_KEYS
KEYS = frozenset(STATE_KEYS)
REFERENCE_FIELDS = ('recovery_filename', 'recovery_digest', 'recovery_bytes')


def document(conn, key):
    if key == CHECKPOINT:
        facts = checkpoint_facts(conn)
        if facts['header'] is None:
            return None
        return {'header': facts['header'], 'weights': [
            {'axis': weight['captured_axis'], 'weight': weight['weight'], 'updated_at': weight['updated_at']}
            for weight in facts['weights']
        ]}
    header = TASTE.read(conn, STATE_KEYS[key])
    if header is None:
        return None
    entries = header.pop('entries')
    for entry in entries:
        row = conn.execute('''SELECT COALESCE(c.identity_key,r.identity_key)
            FROM recordings r LEFT JOIN recordings c ON c.id=r.redirect_recording_id
            WHERE r.id=?''', (entry['recording_id'],)).fetchone()
        entry['current_key'] = row[0] if row else entry.get('unresolved_key') or entry['captured_key']
    return {'header': header, 'entries': entries}


def restore(key, captured, value):
    if key == CHECKPOINT:
        return json.dumps({'saved_at': captured['header']['saved_at'], 'params': value, 'weights': captured['weights']})
    rows = captured['entries']
    if len(value)!=len(rows):
        raise ValueError('Taste comparison traces do not match their ordered owner rows')
    return json.dumps([{'key':r['current_key'],'rank':r['rank'],'score':r['score'],'lane':r['lane'],
                       'lane_weight':r['lane_weight'],'trace':value[index]} for index,r in enumerate(rows)])


def prepare(key, raw):
    value = json.loads(raw) if raw else None
    kind = 'taste-checkpoint' if key == CHECKPOINT else 'taste-comparison'
    if value is None:
        return None, kind, None
    if key == CHECKPOINT:
        if (not isinstance(value,dict) or set(value)!={'saved_at','params','weights'}
                or not isinstance(value['params'],dict) or not isinstance(value['weights'],list)
                or any(not isinstance(k,str) or not isinstance(v,str) for k,v in value['params'].items())):
            raise ValueError('Unsupported taste settings checkpoint')
        for weight in value['weights']:
            if not isinstance(weight,dict) or set(weight)!={'axis','weight','updated_at'}:
                raise ValueError('Unsupported checkpoint weight')
        return value, kind, value['params']
    if not isinstance(value,list):
        raise ValueError('Taste comparison baseline must be an ordered list')
    for item in value:
        if not isinstance(item,dict) or set(item)!={'key','rank','score','trace','lane','lane_weight'}:
            raise ValueError('Unsupported taste comparison entry')
        if not isinstance(item['key'],str) or not item['key']:
            raise ValueError('Comparison entry requires its captured identity')
    return value, kind, [item['trace'] for item in value]


def register(conn, key, value, reference):
    if value is None:
        if TASTE.reference(conn, STATE_KEYS[key]) is not None:
            TASTE.clear(conn, STATE_KEYS[key])
            collection_recovery_epoch.changed(conn)
        return
    if key == CHECKPOINT:
        save_checkpoint(conn, uuid.uuid4().hex, value['saved_at'], reference, value['weights'])
        return
    entries = []
    for position, item in enumerate(value):
        key_now = catalog.resolve_key(conn, item['key'])
        recording = conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key_now,)).fetchone() if key_now else None
        if recording is None:
            raise ValueError('Comparison entry requires a known recording')
        rank = item['rank']
        if rank is not None and (type(rank) is not int or rank <= 0):
            raise ValueError('Comparison rank must be a positive integer')
        if not isinstance(item['lane'], str):
            raise ValueError('Comparison entry requires a lane')
        entries.append(dict(position=position, recording_id=recording[0],
            unresolved_key=None, captured_key=item['key'], rank=rank,
            score=float(item['score']), lane=item['lane'],
            lane_weight=None if item['lane_weight'] is None else float(item['lane_weight'])))
    header = dict(id=1, revision=uuid.uuid4().hex, entries=entries)
    save(conn, key, header, reference)


def save_checkpoint(conn, revision, saved_at, reference, weights):
    captured, seen = [], set()
    for position, row in enumerate(weights):
        axis = taste_axes.identity(conn, row['axis'], create=True)
        if axis in seen:
            raise ValueError('A taste checkpoint must capture each axis once')
        seen.add(axis)
        captured.append(dict(position=position, axis_id=axis, captured_axis=row['axis'], weight=float(row['weight']),
                             updated_at=None if row['updated_at'] is None else float(row['updated_at'])))
    header = dict(id=1, revision=revision, saved_at=float(saved_at), weights=captured)
    save(conn, CHECKPOINT, header, reference)


def save(conn, key, header, reference):
    fields = dict(zip(REFERENCE_FIELDS, reference, strict=True))
    prior = TASTE.read(conn, STATE_KEYS[key]) or {}
    TASTE.write(conn, STATE_KEYS[key], {**header, **fields})
    if any(prior.get(field) != fields[field] for field in REFERENCE_FIELDS):
        collection_recovery_epoch.changed(conn)


def checkpoint_facts(conn):
    header = TASTE.read(conn, STATE_KEYS[CHECKPOINT])
    return {'header': header, 'weights': header.pop('weights') if header else []}


def checkpoint_axes(conn, positions):
    """Restore captured identities; alias edits cannot reinterpret old checkpoints."""
    selected = set(positions)
    result = []
    rows = (TASTE.read(conn, STATE_KEYS[CHECKPOINT]) or {}).get('weights', [])
    for row in rows:
        if row['position'] not in selected:
            continue
        current = conn.execute('SELECT kind,genre_key FROM taste_axes WHERE id=?', (row['axis_id'],)).fetchone()
        if current is None:
            raise ValueError('A retained taste checkpoint requires its captured axis')
        kind, genre = current
        axis = row['axis_id']
        if kind == 'genre':
            axis = taste_axes.identity(conn, 'genre:' + genre_identity.current_key(conn, genre), create=True)
        result.append((axis, row['weight'], row['updated_at']))
    return result


def references(conn):
    for name in TASTE.names:
        value = TASTE.read(conn, name) or {}
        if value.get('recovery_filename'):
            yield tuple(value[field] for field in REFERENCE_FIELDS)
