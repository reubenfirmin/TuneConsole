"""Displayed mix descriptors, independent of track membership and group history."""
from yt_playlist.repos.state_document_files import CONTEXTS
from . import choice_learning_publications as choice_learning_state
from yt_playlist.core.mix_choice_policy import PRECISION, GROUP_FIELDS, visible_option, context, menu_plan, project as project_record


CONTEXT_PREFIX = 'choice_context:'


def available(conn):
    return bool(conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='mix_choice_descriptors'").fetchone())


def descriptor(conn, option):
    return insert_descriptor(conn, visible_option(option))


def insert_descriptor(conn, option):
    option = visible_option(option)
    if 'descriptor_id' in option:
        read_descriptor(conn, option['descriptor_id'])
        return option['descriptor_id']
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    shown = tuple(option.get(key) or '' for key in ('intent', 'label', 'note'))
    for identity, in conn.execute('SELECT id FROM mix_choice_descriptors WHERE intent=? AND label=? AND note=?', shown):
        if _genres(conn, identity) == option['genres']:
            return identity
    identity = conn.execute('INSERT INTO mix_choice_descriptors(intent,label,note) VALUES (?,?,?)', shown).lastrowid
    conn.executemany('INSERT INTO mix_choice_descriptor_genres VALUES (?,?)',
                     ((identity, genre) for genre in option['genres']))
    return identity


def _genres(conn, identity):
    return [row[0] for row in conn.execute(
        'SELECT genre FROM mix_choice_descriptor_genres WHERE descriptor_id=? ORDER BY genre', (identity,))]


def read_descriptor(conn, identity):
    row = conn.execute('SELECT intent,label,note FROM mix_choice_descriptors WHERE id=?', (identity,)).fetchone()
    if row is None:
        raise ValueError('Missing mix choice descriptor')
    return {'intent': row[0], 'label': row[1], 'note': row[2], 'genres': _genres(conn, identity)}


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
        options.append((plan['id'], position, option_id, identity, int(complete), origin))
    conn.execute('INSERT INTO mix_choice_menus VALUES (?,?,?,?,?)',
                 tuple(plan[key] for key in ('id', 'context', 'source_context', 'source_digest', 'context_at')))
    conn.executemany('INSERT INTO mix_choice_options VALUES (?,?,?,?,?,?)', options)


def project(conn, record):
    """Resolve retained menu context and display descriptors."""
    if not record or 'context' not in record:
        return record
    return project_record(record, projection_facts(conn, record.get('id'), record['context'],
                                                 mixes=record.get('format') == 'mixes'))


def projection_facts(conn, opportunity_id, context_id, *, mixes):
    facts = {'context': None, 'context_at': None, 'options': {}}
    if not mixes:
        captured = CONTEXTS.read(conn, CONTEXT_PREFIX + 'independent:' + context_id) if context_id is not None else None
        return {**facts, 'context': captured['context'] if captured else None}
    menu = conn.execute('SELECT context,context_at FROM mix_choice_menus WHERE opportunity_id=?', (opportunity_id,)).fetchone()
    if menu is None:
        return facts
    rows = conn.execute('SELECT option_id,position,descriptor_id,genres_complete,origin FROM mix_choice_options '
                        'WHERE opportunity_id=? ORDER BY position', (opportunity_id,))
    options = {option_id: {'opportunity_id': opportunity_id, 'option_id': option_id, 'position': position,
                           'descriptor_id': descriptor_id, 'genres_complete': complete, 'origin': origin}
               for option_id, position, descriptor_id, complete, origin in rows}
    return {**facts, 'context': menu[0], 'context_at': menu[1], 'options': options}


def expand(conn, option):
    return ({**read_descriptor(conn, option['descriptor_id']), **option}
            if 'descriptor_id' in option else visible_option(option))


def retire(conn, identities):
    """Called after the ledger has removed these exact menu files."""
    conn.executemany('DELETE FROM mix_choice_menus WHERE opportunity_id=?', ((i,) for i in identities))


def collect_dictionary(conn, limit=128):
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    protected = choice_learning_state.descriptors(conn)
    placeholders = ','.join('?' for _ in protected) or '0'
    return conn.execute(f'''DELETE FROM mix_choice_descriptors WHERE id IN (
        SELECT d.id FROM mix_choice_descriptors d
        WHERE NOT EXISTS (SELECT 1 FROM mix_choice_options o WHERE o.descriptor_id=d.id)
        AND d.id NOT IN ({placeholders})
        LIMIT ?)''', (*protected, limit)).rowcount
