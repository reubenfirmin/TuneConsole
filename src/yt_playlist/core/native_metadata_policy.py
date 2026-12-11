"""Validate native evidence and decide source revisions without accessing storage."""
import hashlib
import json
import math

from .evidence_ledger import canonical

FIELDS = frozenset(('tags', 'genre_lookup', 'work_relations', 'song_credits', 'year', 'bpm', 'danceability', 'mood_party', 'mood_aggressive',
                    'music_key', 'music_scale', 'mood_happy', 'mood_sad', 'mood_relaxed',
                    'mood_acoustic', 'instrumental', 'loudness', 'dynamic_complexity',
                    'genre_dortmund', 'genre_rosamerica', 'genre_tzanetakis', 'genre_electronic'))
MAX_OBSERVATIONS = 64
MODEL_SCOPES = frozenset(('recording', 'artist', 'release'))


def profile_value(payload):
    provenance = {key: value for key, value in payload.items() if key not in ('field', 'value')}
    provenance.pop('delivery_id', None)
    match = dict(provenance.get('match_evidence') or {})
    for key in ('input_title', 'input_artist', 'returned_title', 'returned_artist', 'recording_mbid', 'search_score'):
        match.pop(key, None)
    if 'match_evidence' in provenance:
        provenance['match_evidence'] = match
    return {'value': payload['value'], 'provenance': provenance}


def result_hash(values):
    normalized = {payload['field']: profile_value(payload) for payload in values}
    return hashlib.sha256(canonical(normalized)).digest()


def prepare(provider, observations, run_id, now, *, native):
    if (not isinstance(provider, str) or not provider.strip()
            or not isinstance(run_id, str) or not run_id.strip()):
        raise ValueError('Observation provider and delivery ID are required')
    if type(now) not in (int, float) or not math.isfinite(now):
        raise ValueError('Observation time must be finite')
    grouped, prepared = {}, []
    for observation in observations:
        if native and len(prepared) == MAX_OBSERVATIONS:
            raise ValueError('Native metadata exceeds its observation budget')
        payload = observation.payload()
        if native:
            if payload['field'] not in FIELDS:
                raise ValueError('Unsupported native metadata field')
            if payload['unit'] is not None and (not isinstance(payload['unit'], str)
                    or not 0 < len(payload['unit'].encode()) <= 256):
                raise ValueError('Native metadata unit must be bounded text')
        grouped.setdefault((payload['scope'], payload['entity_id']), []).append(payload)
        prepared.append(payload)
    return prepared, grouped


def source_key(provider, scope, entity):
    return json.dumps([provider, scope, entity], separators=(',', ':'), ensure_ascii=False)


def runtime_update(subject, provider, source, previous, head, values, run_id, now):
    normalized = {payload['field']: profile_value(payload) for payload in values}
    digest = result_hash(values)
    replay = head is not None and head['run_id'] == run_id
    if replay:
        changed = (head['result_hash'] != digest if head['result_hash'] is not None else
            any(previous.get('observations', {}).get(name) != value for name, value in normalized.items()))
        if changed:
            raise ValueError('A native metadata run cannot change its result')
    elif head is not None and now <= head['accepted_at']:
        return None
    retained = fold_observations(previous, values, run_id, now)
    current = retained['observations']
    changed = source is None or current != previous.get('observations', {}) or retained['history'] != previous.get('history', [])
    field_sources, history = (retained['field_sources'], retained['history']) if changed else ({}, [])
    return {'revision': (source['revision'] + 1 if source else 1) if changed else None,
            'document': {'observations': current, 'raw': values, 'entry_id': subject['entry_id'],
                'recording_id': subject['recording_id'], 'provider': provider, 'run_id': run_id, 'at': now,
                'field_sources': field_sources, 'history': history,
                'attributions': retained['attributions']} if changed else None,
            'head': None if replay else {'run_id': run_id, 'accepted_at': now, 'result_hash': digest}}


def fold_observations(previous, values, run_id, now):
    """Retain every distinct offer in one response, including repeated fields."""
    attributions = dict(previous.get('attributions', {}))
    for payload in previous.get('raw', ()):
        if previous.get('observations', {}).get(payload['field']) == profile_value(payload):
            attributions.setdefault(payload['field'], {
                key: item for key, item in payload.items() if key not in ('field', 'value')})
    retained = {**previous, 'observations': dict(previous.get('observations', {})),
                'field_sources': dict(previous.get('field_sources', {})),
                'attributions': attributions,
                'history': list(previous.get('history', ())) }
    for payload in values:
        field = payload['field']
        value = profile_value(payload)
        if retained['observations'].get(field) == value:
            continue
        current = {**retained['observations'], field: value}
        field_sources, history = provenance_update(retained, current, run_id, now)
        retained = {**retained, 'observations': current, 'field_sources': field_sources,
                    'history': history, 'run_id': run_id, 'at': now, 'raw': [payload]}
        retained['attributions'][field] = {key: item for key, item in payload.items() if key not in ('field', 'value')}
    return retained


def provenance_update(previous, current, run_id, now):
    """Retain replaced measurements with their original source attribution."""
    prior_values = previous.get('observations', {})
    field_sources = dict(previous.get('field_sources', {}))
    history = list(previous.get('history', ()))
    for field, value in current.items():
        if field not in prior_values or prior_values[field] != value:
            if field in prior_values:
                old = prior_values[field]
                origin = field_sources.get(field)
                if origin is None:
                    raw = previous.get('raw')
                    matches_latest = isinstance(raw, list) and any(
                        payload.get('field') == field and profile_value(payload) == old for payload in raw)
                    origin = [previous.get('run_id'), previous.get('at')] if matches_latest else [None, None]
                details = old.get('provenance', {})
                key = [field, old.get('value'), details.get('kind'), details.get('unit')]
                prior = next((item for item in history if item[:4] == key), None)
                if prior is None:
                    attribution = previous.get('attributions', {}).get(field)
                    history.append([*key, *origin, *origin, 1] + ([attribution] if attribution else []))
                else:
                    prior[6:9] = [*origin, prior[8] + 1]
            field_sources[field] = [run_id, now]
    return field_sources, history
