"""Validate user selections independently of conflict persistence."""
from yt_playlist.core.enrichment_contract import FIELD_COLUMN
from yt_playlist.core import metadata_values


def current_candidates(document, updated_at, now):
    # A conflict remains evidence of disagreement until a decision resolves it.
    # The time of a provider response is provenance, not an expiry deadline.
    return list(document.get('candidates', []))


def prepare_candidates(field, candidates):
    field = 'mb_year' if field == 'year' else field
    metadata_values.scope(field)
    if not isinstance(candidates, (list, tuple)) or len(candidates) > 64:
        raise ValueError('Metadata conflict exceeds its candidate budget')
    prepared = []
    for candidate in candidates:
        if (not isinstance(candidate, dict) or not isinstance(candidate.get('provider'), str)
                or not candidate['provider'] or 'value' not in candidate):
            raise ValueError('A metadata candidate needs its provider and offered value')
        value = metadata_values.prepare_value(field, candidate['value'],
            unit=metadata_values.DEFAULT_UNIT.get(field) if candidate['value'] not in (None, '') else None)
        prepared.append({**candidate, 'prepared': value})
    return field, prepared


def retain_candidates(previous, offered):
    providers = {candidate['provider'] for candidate in offered}
    # A provider returning no value cannot retract a documented disagreement.
    return [candidate for candidate in previous if candidate['provider'] not in providers]


def candidate_history(previous, current, prior_history=()):
    """Keep superseded offers as compact provenance, separate from active votes."""
    history = [list(item) for item in prior_history]
    active = {(candidate['provider'], str(candidate['value'])) for candidate in current}
    for candidate in previous:
        if (candidate['provider'], str(candidate['value'])) in active:
            continue
        provider, value, at = candidate['provider'], candidate['value'], candidate.get('at')
        prior = next((item for item in history if item[0] == provider and item[1] == value), None)
        if prior is None:
            history.append([provider, value, at, at, 1])
        else:
            prior[3], prior[4] = at, prior[4] + 1
    return history


def refreshed_status(previous_status, previous, current):
    # A deliberate choice remains settled when a provider later disagrees.
    # Automatic convergence may reopen when fresh evidence diverges.
    if previous_status == 2:
        return 0
    return previous_status


def agreed(previous, refreshed):
    return len(refreshed) >= 2 and {candidate['provider'] for candidate in previous} <= set(refreshed)


def selected_value(field, value):
    spec = FIELD_COLUMN.get(field)
    if spec is None:
        raise ValueError(f'not a writable enrichment field: {field!r}')
    column, cast = spec
    try:
        prepared = cast(value) if value not in (None, '') else ('' if cast is str else None)
    except (TypeError, ValueError):
        prepared = value
    return column, prepared


def offered_value(current, candidates, value):
    offered = {str(candidate['value']) for candidate in candidates}
    offered.add(str(current) if current is not None else '')
    return value in offered
