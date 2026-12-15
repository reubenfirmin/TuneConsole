"""Current serving documents and publication metadata for choice learning."""
import json

from yt_playlist.core import recurring_choice_contract
from yt_playlist.repos.state_document_files import CHOICES, PATTERNS
from yt_playlist.core.choice_learning_state import (
    ATTRIBUTION, DESCRIPTOR_SURFACES, SURFACES, _number, decode, encode, unchanged_group_report, validate,
)
from yt_playlist.core import sqlite as sqlite3

PREFIX = 'choice_learned:'
# The installed descriptor guards apply to these three owners.
KEYS = tuple(PREFIX + surface for surface in sorted(DESCRIPTOR_SURFACES))
def descriptors(conn):
    return {row['descriptor_id'] for surface in sorted(DESCRIPTOR_SURFACES)
            for row in (read(conn, surface) or {}).get('contexts', [])
            if row.get('descriptor_id') is not None}


def _validate_descriptors(conn, value):
    for identity in {row['descriptor_id'] for row in value.get('contexts', [])
                     if row.get('descriptor_id') is not None}:
        if conn.execute('SELECT 1 FROM mix_choice_descriptors WHERE id=?', (identity,)).fetchone() is None:
            raise sqlite3.IntegrityError('Unknown captured mix descriptor')


def write(conn, surface, value, at):
    if not conn.in_transaction:
        raise ValueError('Choice learning publication requires the outer transaction')
    validate(surface, value)
    _number(at)
    if surface == recurring_choice_contract.SURFACE:
        previous = PATTERNS.read(conn, 'current')
        identity = previous['id'] + 1 if previous is not None else 1
        PATTERNS.write(conn, 'current', {'id': identity, 'built_at': at, 'document': value})
        return identity
    if surface in DESCRIPTOR_SURFACES and (previous := CHOICES.read(conn, surface)):
        if surface == 'group_choice_bandit' and unchanged_group_report(previous['document'], value, at):
            return previous['id']
    identity = (CHOICES.read(conn, 'sequence') or 0) + 1
    CHOICES.write(conn, 'sequence', identity)
    save(conn, surface, identity, at, encode(value))
    return identity


def save(conn, surface, identity, at, document):
    if surface == recurring_choice_contract.SURFACE:
        PATTERNS.write(conn, 'current', {'id': identity, 'built_at': at, 'document': json.loads(document)})
        return
    value = json.loads(document)
    _validate_descriptors(conn, value)
    CHOICES.write(conn, surface, {'id': identity, 'built_at': at, 'document': value})
    CHOICES.write(conn, 'header:' + surface, publication_header(surface, identity, at, value))


def read(conn, surface, *, store=None):
    if surface == recurring_choice_contract.SURFACE:
        publication = recurring_publication(conn, store=store)
        return publication['document'] if publication is not None else None
    row = CHOICES.read(conn, surface)
    return row['document'] if row is not None else None


def recurring_publication(conn, *, store=None):
    value = PATTERNS.read(conn, 'current')
    if value is None:
        return None
    try:
        if not isinstance(value, dict) or set(value) != {'id', 'built_at', 'document'} or type(value['id']) is not int:
            return None
        recurring_choice_contract.validate(value['document'])
    except ValueError:
        return None
    return value


def _selected_fields(fields, row):
    return {key: row[key] for key in fields if key in row}


def refresh_input(conn, surface, *, store=None):
    """Read ranking keys and decay inputs without transferring learned vectors or songs."""
    if surface not in ('choice_bandit', 'choice_interests'):
        raise ValueError('Unknown choice refresh input')
    header = CHOICES.read(conn, 'header:' + surface)
    return header['refresh'] if header is not None else None


def publication_header(surface, identity, at, value):
    return {'id': identity, 'built_at': at, 'present': bool(value),
            'refresh': refresh_fields(surface, value) if surface in ('choice_bandit', 'choice_interests') else None}


def refresh_fields(surface, value):
    """The small refresh document is published atomically with its model body."""
    if surface == 'choice_bandit':
        fields = ('state_version', 'expires_at')
    elif surface == 'choice_interests':
        fields = ('interest_version', 'schema', 'policy')
    else:
        raise ValueError('Unknown choice refresh input')
    result = _selected_fields(fields, value)
    if isinstance(value.get('contexts'), list):
        context_fields = ('format', 'at', 'days', 'episodes', 'episode_support', 'descriptor_id', *ATTRIBUTION)
        result['contexts'] = [_selected_fields(context_fields, context) for context in value['contexts']]
    return result


def present(conn, surface, *, store=None):
    if surface == recurring_choice_contract.SURFACE:
        return PATTERNS.reference(conn, 'current') is not None
    header = CHOICES.read(conn, 'header:' + surface)
    return bool(header and header['present'])


def clear(conn):
    """Retire disposable learners without erasing accumulated Listening patterns."""
    if not conn.in_transaction:
        raise ValueError('Choice learning invalidation requires the outer transaction')
    for surface in sorted(DESCRIPTOR_SURFACES):
        CHOICES.clear(conn, surface)
        CHOICES.clear(conn, 'header:' + surface)
    # Listening patterns survive artist reconciliation and broad invalidation.
    # Keep the last completed report until a successful replay replaces it;
    # retaining its input observations is not a substitute for retaining it.
