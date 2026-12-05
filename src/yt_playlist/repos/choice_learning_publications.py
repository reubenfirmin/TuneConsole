"""Current serving documents and publication metadata for choice learning."""
import json

from yt_playlist.core import recurring_choice_contract
from yt_playlist.repos import worker_settings
from yt_playlist.core.choice_learning_state import (
    ATTRIBUTION, DESCRIPTOR_SURFACES, SURFACES, _number, decode, encode, unchanged_group_report, validate,
)
from yt_playlist.core.db_revisions import setting_reads

PREFIX = 'choice_learned:'
# The installed descriptor guards apply to these three owners.
KEYS = tuple(PREFIX + surface for surface in sorted(DESCRIPTOR_SURFACES))
ID = 'choice_learning_id_high_water'
DESCRIPTORS = f"""SELECT c.value->>'$.descriptor_id'
    FROM settings p,json_each(p.value,'$.document.contexts') c
    WHERE p.key IN {KEYS} AND c.value->>'$.descriptor_id' IS NOT NULL"""


def write(conn, surface, value, at):
    if not conn.in_transaction:
        raise ValueError('Choice learning publication requires the outer transaction')
    validate(surface, value)
    _number(at)
    if surface in DESCRIPTOR_SURFACES and (raw := worker_settings.read(conn, PREFIX + surface)):
        previous = json.loads(raw)
        if surface == 'group_choice_bandit' and unchanged_group_report(previous['document'], value, at):
            return previous['id']
    identity = int(worker_settings.read(conn, ID, '0')) + 1
    worker_settings.save(conn, ID, str(identity))
    save(conn, surface, identity, at, encode(value))
    return identity


def save(conn, surface, identity, at, document):
    row = json.dumps({'id': identity, 'built_at': at, 'document': json.loads(document)}, separators=(',', ':'))
    worker_settings.save(conn, PREFIX + surface, row)


def read(conn, surface, *, store=None):
    key = PREFIX + surface
    with setting_reads(store, (key,)):
        row = conn.execute("SELECT value->'$.document' FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row is not None else None


def recurring_publication(conn, *, store=None):
    key = PREFIX + recurring_choice_contract.SURFACE
    with setting_reads(store, (key,)):
        raw = worker_settings.read(conn, key)
    if raw is None:
        return None
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or set(value) != {'id', 'built_at', 'document'} or type(value['id']) is not int:
            return None
        recurring_choice_contract.validate(value['document'])
    except ValueError:
        return None
    return value


def _selected_fields(fields, row):
    return {key: json.loads(value) for key, value in zip(fields, row, strict=True) if value is not None}


def refresh_input(conn, surface, *, store=None):
    """Read ranking keys and decay inputs without transferring learned vectors or songs."""
    if surface == 'choice_bandit':
        fields = ('state_version', 'expires_at')
    elif surface == 'choice_interests':
        fields = ('interest_version', 'schema', 'policy')
    else:
        raise ValueError('Unknown choice refresh input')
    columns = ','.join('value -> ?' for _ in fields)
    key = PREFIX + surface
    with setting_reads(store, (key,)):
        row = conn.execute("SELECT json_type(value,'$.document.contexts')," + columns +
                           ' FROM settings WHERE key=?', (*(f'$.document.{field}' for field in fields), key)).fetchone()
        if row is None:
            return None
        result = _selected_fields(fields, row[1:])
        if row[0] == 'array':
            context_fields = ('format', 'at', 'days', 'episodes', 'episode_support', 'descriptor_id', *ATTRIBUTION)
            columns = ','.join('c.value -> ?' for _ in context_fields)
            contexts = conn.execute('SELECT ' + columns + ' FROM settings p,'
                                    "json_each(p.value,'$.document.contexts') c WHERE p.key=? ORDER BY c.key",
                                    (*context_fields, key))
            result['contexts'] = [_selected_fields(context_fields, context) for context in contexts]
    return result


def present(conn, surface, *, store=None):
    key = PREFIX + surface
    with setting_reads(store, (key,)):
        return conn.execute("SELECT 1 FROM settings WHERE key=? AND value->'$.document'<>'{}'",
                            (key,)).fetchone() is not None


def clear(conn):
    """Retire disposable learners without erasing accumulated Listening patterns."""
    if not conn.in_transaction:
        raise ValueError('Choice learning invalidation requires the outer transaction')
    for key in KEYS:
        row = conn.execute("SELECT value->>'id' FROM settings WHERE key=?", (key,)).fetchone()
        if row:
            worker_settings.save(conn, key, None)
    # Listening patterns survive artist reconciliation and broad invalidation.
    # Keep the last completed report until a successful replay replaces it;
    # retaining its input observations is not a substitute for retaining it.
