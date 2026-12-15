"""Retry schedules, provider coverage, and configuration refresh decisions."""
import json
from yt_playlist.core.sqlite import IntegrityError
from .metadata_values import ITEM_FIELDS



def has_suggestions(fields):
    return any(value is not None and value != [] and value != {} and
               (not isinstance(value, str) or value.strip()) for value in fields.values())


def attempt_status(fields, retry):
    if type(retry) is not bool:
        raise ValueError('Provider retry flag must be a boolean')
    return 'retry' if retry else 'found' if has_suggestions(fields) else 'no_match'


def stale_attempt(previous, prior, captured, run_id, now):
    return previous is not None and (now <= previous['at'] or captured.at <= previous['at']
                                    or bool(run_id) and prior.get('run_id') == run_id)


def attempt_state(previous, cycle, fields, *, now, retry, retry_after, error, prior=None, runtime=False):
    same_cycle = previous is not None and previous['cycle'] == cycle
    failures = ((previous['failures'] if same_cycle else 0) + 1) if retry else 0
    deadline = max(now + min(3600, 30 * 2 ** min(failures - 1, 7)), retry_after) if retry else 0
    retained = {**(prior or {} if same_cycle else {}), **fields}
    # A complete recheck that supplies no track genre supersedes that provider's
    # old genre answer. Keep other facts from the same cycle and retain all
    # previous answers while a transient retry is pending.
    if not retry and 'genre' not in fields:
        retained.pop('genre', None)
    if runtime:
        if 'year' in fields and 'mb_year' not in fields:
            retained.pop('mb_year', None)
        elif 'mb_year' in fields and 'year' not in fields:
            retained.pop('year', None)
    return {'at': now, 'status': attempt_status(fields, retry), 'fields': retained, 'failures': failures,
            'retry_at': deadline, 'error': '' if runtime else error, 'reset_fields': not same_cycle}


def attempt_document(subject, provider, result, run_id, error, genre_tags=()):
    document = {'entry_id': subject['entry_id'], 'recording_id': subject['recording_id'],
                'input_video_id': subject['video_id'], 'provider': provider,
                'fields': result['fields'], 'at': result['at']}
    if genre_tags or result['fields'].get('genre'):
        document['genre_tags'] = list(genre_tags)
    if run_id is not None:
        document['run_id'] = run_id
    if error:
        document['error'] = error
    return document


def answer_history(previous, current):
    """Fold earlier answers into compact permanent provenance."""
    history = [list(item) for item in previous.get('history', ())]
    prior_at = previous.get('at')
    for field, value in previous.get('fields', {}).items():
        if current.get(field) == value:
            continue
        source = (previous.get('inputs', {}).get(field,
                  [previous.get('entry_id'), previous.get('input_video_id')])
                  if ('mb_year' if field == 'year' else field) in ITEM_FIELDS else None)
        prior = next((item for item in history if item[0] == field and item[1] == value
                      and (item[5] if len(item) > 5 else None) == source), None)
        if prior is None:
            history.append([field, value, prior_at, prior_at, 1] + ([source] if source else []))
        else:
            prior[3], prior[4] = prior_at, prior[4] + 1
    return history


def alternative_available(row, now):
    return row['provider_id'] is not None


def observation_page_bounds(after_id, limit):
    if type(limit) is not int or not 1 <= limit <= 512:
        raise ValueError('Observation page size must be between 1 and 512')
    if type(after_id) is not int or after_id < 0:
        raise ValueError('Invalid observation cursor')


def _default_provenance(scope, entity):
    return {
        'schema': 1, 'scope': scope, 'entity_id': entity,
        'unit': None, 'source_path': None, 'provider_version': None,
        'model_version': None, 'derivation_version': None,
        'dependencies': [], 'match_evidence': {},
    }


def runtime_observations(row, data, after_id):
    # The current file folds replaced values into a compact history. Expose
    # those values through the same paged reader, before the current heads.
    # A wide per-source cursor leaves room for continuing enrichment without
    # overlapping the next source's IDs.
    provider, scope, entity = row['provider'], row['scope'], row['entity_id']
    history = []
    for item in data.get('history', ()):
        field, value, kind, unit, first_run, first_at, last_run, last_at, count = item[:9]
        history.append((field, value, first_run, first_at, {
            **_default_provenance(scope, entity),
            **(item[9] if len(item) > 9 else {}),
            'schema': 1, 'scope': scope, 'entity_id': entity, 'kind': kind,
            'unit': unit, 'delivery_id': first_run, 'last_delivery_id': last_run,
            'last_observed_at': last_at, 'count': count}))
    current = []
    for field, value in sorted(data['observations'].items()):
        origin = data.get('field_sources', {}).get(field)
        provenance = {**_default_provenance(scope, entity),
                      **value.get('provenance', {}), **data.get('attributions', {}).get(field, {})}
        # XXX: legacy native document raw field reader (#2628)
        for raw in data.get('raw', ()):
            if raw.get('field') == field and raw.get('value') == value['value']:
                provenance.update({key: item for key, item in raw.items() if key not in ('field', 'value')})
        provenance['delivery_id'] = origin[0] if origin else data.get('run_id')
        current.append((field, value['value'], provenance['delivery_id'],
                        origin[1] if origin else data.get('at'), provenance))
    for position, (field, value, delivery, observed_at, provenance) in enumerate((*history, *current), 1):
        cursor = row['cursor'] * (1 << 32) + position
        if cursor > after_id:
            yield {'id': cursor, 'delivery_id': delivery, 'provider': provider,
                'entry_id': data.get('entry_id'), 'recording_id': data.get('recording_id'),
                'observed_at': observed_at, 'field': field,
                'value': value, 'provenance': provenance}


def integration_retry(provider, previous, *, now, retry_after, error):
    failures = (previous['failures'] if previous else 0) + 1
    deadline = max(retry_after, now + min(3600, 30 * 2 ** min(failures - 1, 7)),
                   previous['retry_at'] if previous else 0)
    return dict(provider=provider, failures=failures, retry_at=deadline, error=error)


def artwork_retry(previous, outcome, now):
    failures = ((previous['failures'] or 0) if previous else 0) + 1 if outcome.status == 'retry' else 0
    retry_at = now + max(outcome.retry_in, min(900, 60 * 2 ** min(failures - 1, 4))) if failures else 0
    return dict(status=outcome.status, failures=failures, retry_at=retry_at, error=outcome.error)


def coverage_status(configured, state, pending):
    if configured != 'available':
        return configured
    return state or ('pending' if pending else 'unknown')


def log_scope(field):
    return ('release' if field in ('year', 'label', 'mb_release_ids', 'cover_url') else
            'item' if field in ('popularity', 'gain', 'loudness', 'dynamic_complexity') else 'recording')


def identifiers(field, value, *, strict):
    if not value or field not in ('mb_recording_id', 'isrc'):
        return None, []
    supplied = value if isinstance(value, (list, tuple)) else [value]
    if strict and (len(supplied) > 1024 or any(not isinstance(identifier, str) or
            not 0 < len(identifier.encode()) <= 4096 for identifier in supplied)):
        raise ValueError('Identifier evidence requires bounded nonempty text')
    return 'musicbrainz' if field == 'mb_recording_id' else 'isrc', [str(identifier) for identifier in supplied]


def configuration_changes(configuration, inputs):
    changes = []
    for provider, current in configuration.items():
        previous = inputs['configuration'].get(provider)
        changed = previous is not None and (previous['fingerprint'] != current['fingerprint'] or
                  previous['status'] != 'available' and current['status'] == 'available')
        replace = previous is None or any(previous[key] != current[key] for key in ('fingerprint', 'status'))
        clear = current['status'] != 'available' and inputs['frontiers'].get(provider) is not None
        restart = current['status'] == 'available' and changed
        if replace or clear or restart:
            changes.append(dict(provider=provider, current=current, replace=replace, clear=clear, restart=restart))
    return changes


def refresh_page(rows, cutoff, *, runtime):
    jobs = []
    for row in rows:
        if runtime:
            newer = row['at'] is not None and row['at'] * 1_000_000 > cutoff
            completed = newer and row['status'] != 'retry'
        else:
            newer = row['last_attempt'] > cutoff
            completed = row['completed_attempt'] > cutoff
        # A prior provider answer can exist before the recording's first full
        # enrichment. Queue that answer for recheck without discarding it.
        if (row['first_enriched_at'] is not None or row['at'] is not None) and not completed:
            jobs.append(row['id'])
    return jobs
