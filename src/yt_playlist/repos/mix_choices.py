"""Displayed mix descriptors, independent of track membership and group history."""
import json

from yt_playlist.repos import worker_settings
from . import choice_learning_publications as choice_learning_state
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core.mix_choice_policy import PRECISION, GROUP_FIELDS, visible_option, context, menu_plan, project as project_record


CONTEXT_PREFIX = 'choice_context:'


def available(conn):
    return bool(conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='mix_choice_descriptors'").fetchone())


def descriptor(conn, option):
    return insert_descriptor(conn, visible_option(option))


def insert_descriptor(conn, option):
    if 'descriptor_id' in option:
        read_descriptor(conn, option['descriptor_id'])
        return option['descriptor_id']
    shown = (*(option.get(key) or '' for key in ('intent', 'label', 'note')), canonical(option['genres']).decode())
    conn.execute('INSERT INTO mix_choice_descriptors(intent,label,note,genres_json) VALUES (?,?,?,?) '
                 'ON CONFLICT(intent,label,note,genres_json) DO NOTHING', shown)
    return conn.execute('SELECT id FROM mix_choice_descriptors WHERE intent=? AND label=? AND note=? AND genres_json=?',
                        shown).fetchone()[0]


def read_descriptor(conn, identity):
    row = conn.execute('SELECT intent,label,note,genres_json FROM mix_choice_descriptors WHERE id=?', (identity,)).fetchone()
    if row is None:
        raise ValueError('Missing mix choice descriptor')
    return {'intent': row[0], 'label': row[1], 'note': row[2], 'genres': json.loads(row[3])}


def menu_exists(conn, opportunity_id):
    return available(conn) and conn.execute(
        'SELECT 1 FROM mix_choice_menus WHERE opportunity_id=?', (opportunity_id,)).fetchone() is not None


def publish_menu(conn, record, context_id, *, source=None):
    """Commit descriptors before acknowledging the menu; reuse verifies its source."""
    insert_menu(conn, menu_plan(record, context_id, source=source))
    return project(conn, record)


def insert_menu(conn, plan):
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    prior = conn.execute('SELECT source_digest FROM mix_choice_menus WHERE opportunity_id=?', (plan['id'],)).fetchone()
    if prior:
        if prior[0] != plan['source_digest']:
            raise ValueError('Mix menu source changed during preparation')
        return
    options = []
    option_ids = set()
    for position, option in enumerate(plan['options'], 1):
        option_id = str(option['id'])
        origin = option.get('genre_origin', 'rendered')
        if option_id in option_ids or origin not in ('rendered', 'legacy_tracks'):
            raise ValueError('Invalid captured mix choice')
        option_ids.add(option_id)
        identity = insert_descriptor(conn, option)
        complete = bool(option.get('genres_complete', True))
        options.append((option_id, position, identity, int(complete), origin))
    conn.execute('INSERT INTO mix_choice_menus VALUES (?,?,?,?,?,?)',
                 (*[plan[key] for key in ('id', 'context', 'source_context', 'source_digest', 'context_at')],
                  json.dumps(options, ensure_ascii=False)))


def project(conn, record):
    """Resolve retained menu context and display descriptors."""
    if not record or 'context' not in record:
        return record
    return project_record(record, projection_facts(conn, record.get('id'), record['context'],
                                                 mixes=record.get('format') == 'mixes'))


def projection_facts(conn, opportunity_id, context_id, *, mixes):
    facts = {'context': None, 'context_at': None, 'options': {}}
    if not mixes:
        raw = worker_settings.read(conn, CONTEXT_PREFIX + 'independent:' + context_id) if context_id is not None else None
        return {**facts, 'context': json.loads(raw)['context'] if raw else None}
    menu = conn.execute('SELECT context,context_at,options FROM mix_choice_menus WHERE opportunity_id=?', (opportunity_id,)).fetchone()
    if menu is None:
        return facts
    options = {option_id: {'opportunity_id': opportunity_id, 'option_id': option_id, 'position': position,
                           'descriptor_id': descriptor_id, 'genres_complete': complete, 'origin': origin}
               for option_id, position, descriptor_id, complete, origin in json.loads(menu[2])}
    return {**facts, 'context': menu[0], 'context_at': menu[1], 'options': options}


def expand(conn, option):
    return ({**read_descriptor(conn, option['descriptor_id']), **option}
            if 'descriptor_id' in option else visible_option(option))


def retire(conn, identities):
    """Called after the ledger has removed these exact menu files."""
    conn.executemany('DELETE FROM mix_choice_menus WHERE opportunity_id=?', ((i,) for i in identities))


def collect_dictionary(conn, limit=128):
    return conn.execute(f'''DELETE FROM mix_choice_descriptors WHERE id IN (
        SELECT d.id FROM mix_choice_descriptors d
        WHERE d.id NOT IN (
            SELECT o.value->>2 FROM mix_choice_menus m,json_each(m.options) o
            UNION {choice_learning_state.DESCRIPTORS}
        )
        LIMIT ?)''', (limit,)).rowcount
