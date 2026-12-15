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


_BOILERPLATE_PROVENANCE_KEYS = frozenset(('schema', 'scope', 'entity_id', 'delivery_id'))


def _compact_provenance(provenance):
    cleaned = {}
    for key, value in provenance.items():
        if key in _BOILERPLATE_PROVENANCE_KEYS or value is None or value == [] or value == {}:
            continue
        cleaned[key] = value
    return cleaned


def _compact_attribution(payload, obs_provenance=None):
    cleaned = _compact_provenance({key: value for key, value in payload.items() if key not in ('field', 'value')})
    if obs_provenance:
        cleaned = {key: value for key, value in cleaned.items() if obs_provenance.get(key) != value}
    return cleaned


def profile_value(payload):
    provenance = {key: value for key, value in payload.items() if key not in ('field', 'value')}
    match = dict(provenance.get('match_evidence') or {})
    for key in ('input_title', 'input_artist', 'returned_title', 'returned_artist', 'recording_mbid', 'search_score'):
        match.pop(key, None)
    if match:
        provenance['match_evidence'] = match
    else:
        provenance.pop('match_evidence', None)
    return {'value': payload['value'], 'provenance': _compact_provenance(provenance)}


# XXX: legacy native profile_value hash fallback for in-flight replays (#2628)
def _legacy_profile_value(payload):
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


# XXX: legacy native result_hash fallback for in-flight replays (#2628)
def legacy_result_hash(values):
    normalized = {payload['field']: _legacy_profile_value(payload) for payload in values}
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


def parse_source_key(key):
    try:
        parts = json.loads(key)
    except (TypeError, ValueError):
        return None, None
    if isinstance(parts, list) and len(parts) == 3:
        return parts[1], parts[2]
    return None, None


def hydrate_source_values(observations, scope, entity_id):
    if not isinstance(observations, dict) or (scope is None and entity_id is None):
        return observations
    hydrated = {}
    for field, entry in observations.items():
        if isinstance(entry, dict) and isinstance(entry.get('provenance'), dict):
            provenance = dict(entry['provenance'])
            if scope is not None:
                provenance.setdefault('scope', scope)
            if entity_id is not None:
                provenance.setdefault('entity_id', entity_id)
            hydrated[field] = {**entry, 'provenance': provenance}
        else:
            hydrated[field] = entry
    return hydrated


def empty_tags_miss(values):
    return bool(values) and all(payload['field'] == 'tags' and payload['value'] == [] for payload in values)


def runtime_update(subject, provider, source, previous, head, values, run_id, now):
    if source is None and empty_tags_miss(values):
        return None
    normalized = {payload['field']: profile_value(payload) for payload in values}
    digest = result_hash(values)
    replay = head is not None and head['run_id'] == run_id
    if replay:
        changed = (head['result_hash'] not in (digest, legacy_result_hash(values)) if head['result_hash'] is not None else
            any(previous.get('observations', {}).get(name) != value for name, value in normalized.items()))
        if changed:
            raise ValueError('A native metadata run cannot change its result')
    elif head is not None and now <= head['accepted_at']:
        return None
    retained = fold_observations(previous, values, run_id, now)
    current = retained['observations']
    changed = source is None or current != previous.get('observations', {}) or retained['history'] != previous.get('history', [])
    field_sources, history = (retained['field_sources'], retained['history']) if changed else ({}, [])
    document = None
    if changed:
        document = {'observations': current, 'entry_id': subject['entry_id'],
                    'recording_id': subject['recording_id'], 'provider': provider, 'run_id': run_id, 'at': now,
                    'field_sources': field_sources}
        if history:
            document['history'] = history
        if retained['attributions']:
            document['attributions'] = retained['attributions']
    return {'revision': (source['revision'] + 1 if source else 1) if changed else None,
            'document': document,
            'head': None if replay else {'run_id': run_id, 'accepted_at': now, 'result_hash': digest}}


def fold_observations(previous, values, run_id, now):
    """Retain every distinct offer in one response, including repeated fields."""
    attributions = dict(previous.get('attributions', {}))
    # XXX: legacy native document raw field reader (#2628)
    for payload in previous.get('raw', ()):
        obs = previous.get('observations', {}).get(payload['field'])
        if obs in (profile_value(payload), _legacy_profile_value(payload)):
            delta = _compact_attribution(payload, obs.get('provenance'))
            if delta:
                attributions.setdefault(payload['field'], delta)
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
                    'history': history, 'run_id': run_id, 'at': now}
        delta = _compact_attribution(payload, value['provenance'])
        if delta:
            retained['attributions'][field] = delta
        else:
            retained['attributions'].pop(field, None)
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
                    # XXX: legacy native document raw field reader (#2628)
                    raw = previous.get('raw')
                    matches_latest = isinstance(raw, list) and any(
                        payload.get('field') == field and old in (profile_value(payload), _legacy_profile_value(payload))
                        for payload in raw)
                    origin = [previous.get('run_id'), previous.get('at')] if matches_latest else [None, None]
                details = old.get('provenance', {})
                key = [field, old.get('value'), details.get('kind'), details.get('unit')]
                prior = next((item for item in history if item[:4] == key), None)
                if prior is None:
                    archived = {k: v for k, v in details.items() if k not in ('kind', 'unit')}
                    attribution = {**archived, **(previous.get('attributions', {}).get(field) or {})}
                    history.append([*key, *origin, *origin, 1] + ([attribution] if attribution else []))
                else:
                    prior[6:9] = [*origin, prior[8] + 1]
            field_sources[field] = [run_id, now]
    return field_sources, history
