"""Provider precedence and reuse rules, independent of storage."""
import json
from collections.abc import Mapping

from yt_playlist.core.metadata_contract import Capture, PROVIDER_FIELDS
from yt_playlist.core.metadata_values import ITEM_FIELDS, RECORDING_FIELDS, scope
from yt_playlist.util import genre_catalog


def canonical_fields(fields):
    return {'mb_year' if field == 'year' else field: value for field, value in fields.items()
            if ('mb_year' if field == 'year' else field) in (*ITEM_FIELDS, *RECORDING_FIELDS)}


def result_fields(provider, fields, run_id):
    if not isinstance(fields, Mapping) or len(fields) > len(PROVIDER_FIELDS) or fields.keys() - set(PROVIDER_FIELDS):
        raise ValueError('Unsupported provider result fields')
    if not isinstance(provider, str) or not 0 < len(provider.encode()) <= 4096:
        raise ValueError('A provider result needs a bounded provider identity')
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip() or len(run_id.encode()) > 4096):
        raise ValueError('A provider result needs a bounded run identity')
    if 'year' in fields and 'mb_year' in fields:
        validate_fields({'year': fields['mb_year']}, {'year': fields['year']})
    if 'artist_credits' in fields:
        from yt_playlist.core.artist_credits import normalize_credit
        credit = normalize_credit('', fields['artist_credits'], provider)
        if any(member.provider not in (provider, 'musicbrainz' if provider == 'lastfm' else provider)
               or not (member.raw_id or member.raw_browse_id) for member in credit.members):
            raise ValueError('Artist credit needs explicit provider identities')
    return canonical_fields(fields)


def validate_capture(subject, provider, fields, captured, *, run_id=None, complete=False):
    if captured is None:
        return
    if (not isinstance(captured, Capture) or
            (captured.entry, captured.recording, captured.video, captured.provider) !=
            (subject['entry_id'], subject['recording_id'], subject['video_id'], provider) or
            run_id is not None and captured.run != run_id):
        raise ValueError('Provider result has a different captured input or fields')
    validate_fields(captured.fields, fields)
    if complete and captured.fields != fields:
        raise ValueError('Provider completion must account for its whole captured result')


def validate_delivery(subject, provider, delivery, *, run_id=None):
    if (delivery is None or delivery['key_contract'] == 'legacy_record' or
            (delivery['provider'], delivery['input_entry_id'], delivery['input_recording_id'], delivery['input_video_id']) !=
            (provider, subject['id'], subject['recording_id'], subject['video_id'])):
        raise ValueError('Provider result has a different provider or captured input')
    if run_id is not None and delivery['delivery_key'] != 'enrichment-result:' + run_id:
        raise ValueError('Provider result belongs to a different run')


def provider_wins(field, value, provider, previous, current_genre, providers):
    rank = {name: index for index, name in enumerate(providers)}
    refinement = False
    if field == 'genre' and previous in rank:
        refinement = genre_catalog.is_subgenre(value, current_genre)
        if previous != provider and genre_catalog.is_subgenre(current_genre, value):
            return False
    return refinement or previous not in rank or rank[previous] >= rank.get(provider, len(rank))


def selected_genre(answers, providers):
    """Choose from ranked track tags, with provider order breaking equal support.

    A provider supports a broad label when it reports that label or a documented
    subgenre. A label must have been reported by at least one provider; we do not
    synthesize an ancestor as a provider claim.
    """
    ranked = {}
    for name in providers:
        values = answers.get(name)
        if isinstance(values, str):
            values = (values,)
        seen = set()
        for value in values or ():
            if not isinstance(value, str) or not value.strip():
                continue
            label = genre_catalog.canonical_name(value)
            key = genre_catalog.normalize(label)
            if key and key not in seen:
                ranked.setdefault(name, []).append((label, value))
                seen.add(key)
    if not ranked:
        return None
    options = list(dict.fromkeys(label for name in providers for label, _ in ranked.get(name, ())))
    def support(option):
        return sum(any(label == option or genre_catalog.is_subgenre(label, option)
                       for label, _ in ranked.get(name, ())) for name in providers)
    best = max(support(option) for option in options)
    for name in providers:
        for label, original in ranked.get(name, ()):
            if support(label) == best:
                return original, name
    return None


def validate_fields(supplied, fields):
    encode = lambda value: json.dumps(value, sort_keys=True, allow_nan=False)
    if any(field not in supplied or encode(supplied[field]) != encode(value) for field, value in fields.items()):
        raise ValueError('Provider fields differ from their supplying result')


def scoped_fields(subject, data):
    if data.get('recording_id') != subject['recording_id']:
        return {}
    inputs = data.get('inputs', {})
    return {field: value for field, value in data.get('fields', {}).items()
            if field in RECORDING_FIELDS or inputs.get(field,
                [data.get('entry_id'), data.get('input_video_id')]) == [subject['entry_id'], subject['video_id']]}


def reusable_observation(subject, field, value, row):
    """Return whether a retained observation can supply this exact subject."""
    if row is None or row['value'].kind in ('unresolved', 'withdrawn'):
        return False
    validate_fields({field: row['value'].selected()}, {field: value})
    if field in RECORDING_FIELDS and row['field_scope'] == 'legacy_recording':
        return 'transfer'
    return (row['recording_id'] == subject['recording_id'] and row['field_scope'] == scope(field)
            and (field in RECORDING_FIELDS or row['entry_id'] == subject['entry_id']))


def replaces_hint(layout, source, current, hints):
    if layout == 'runtime':
        return source in ('catalog_import', 'discovery_import')
    return any(hint['value'].kind not in ('unresolved', 'withdrawn') and hint['value'].selected() == current
               for hint in hints)


def reusable_recording_fields(inputs):
    """An equivalent recording may supply absent base selections only."""
    if inputs['layout'] == 'runtime' and inputs['target_entry'] is None:
        return ()
    return tuple(field for field in RECORDING_FIELDS
        if inputs['before'].get(field) not in (None, '') and inputs['after'].get(field) in (None, '')
        and field not in inputs['selected'])


def reused_recording_selection(inputs, field):
    """Carry a selected identity, rather than resolve its historical label again."""
    from yt_playlist.core import metadata_values
    before = inputs['before']
    source = inputs['sources'].get(field) or 'catalog_merge'
    history = inputs['history'].get(field)
    if history and history[3] == source:
        value, genre, at = history[5], history[6], history[7]
        evidence = {'recording_id': before['id'], 'selection_id': history[0]}
    else:
        value, genre, at = before[field], before['genre_key'] if field == 'genre' else None, None
        evidence = {'recording_id': before['id']}
    prepared = metadata_values.prepare_value(field, value, genre=genre,
        unit=metadata_values.DEFAULT_UNIT.get(field) if value not in (None, '') else None)
    return value, prepared, source, at, evidence
