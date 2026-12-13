"""Move retained documents out of settings without changing their publications."""
import json

from yt_playlist.core.command_contract import PREFIX
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import COMMANDS, CONTEXTS, HISTORY, HOME, LISTENER, PATTERNS

NAME = 'state_document_storage'
HOME_SESSIONS = {
    'home_mix_vibe_updated_at_session': 'vibe-session',
    'home_mix_tuning_updated_at_session': 'tuning-session',
}
LISTENER_KEYS = ('listener_permanent_v2', 'listener_permanent_work_v2', 'listener_choice_support_v2')
FIXED = {
    'early_adopter_previous_history': (HISTORY, 'previous'),
    'repair_shared_policies_v1': (HISTORY, 'shared-policy-repair'),
    'home_mix_vibe_updated_at_session': (HOME, 'vibe-session'),
    'home_shown': (HOME, 'offer-window'),
}
KEYS = (*LISTENER_KEYS, *FIXED, 'library_taste_summary', 'choice_learned:recurring_now')


def _rows(conn):
    return conn.execute('SELECT key,value FROM settings WHERE key IN (' +
                        ','.join('?' for _ in KEYS) + ') OR key GLOB ? OR key GLOB ? ORDER BY rowid',
                        (*KEYS, 'choice_context:*', PREFIX + '*')).fetchall()


def install(conn, _context):
    rows = _rows(conn)
    commands = []
    documents = []
    try:
        for key, raw in rows:
            value = json.loads(raw)
            if key.startswith(PREFIX):
                if 'trigger' in value and 'triggers' not in value:
                    trigger = value.pop('trigger')
                    value['triggers'] = [] if trigger['kind'] == 'manual' else [trigger]
                commands.append({'id': key, **value})
            elif key in LISTENER_KEYS or key == 'library_taste_summary':
                value['payload'] = json.loads(value['payload'])
                if key in LISTENER_KEYS:
                    owner, name = LISTENER, LISTENER.names[LISTENER_KEYS.index(key)]
                else:
                    owner, name = HOME, 'taste-summary'
                documents.append((owner, name, value))
            elif key == 'choice_learned:recurring_now':
                # Preserve support and developing results regardless of the old
                # format marker. Runtime serving checks the actual document.
                value['document'].pop('schema', None)
                documents.append((PATTERNS, 'current', value))
            elif key.startswith('choice_context:'):
                documents.append((CONTEXTS, key, value))
            else:
                owner, name = FIXED[key]
                documents.append((owner, name, value))
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise MigrationError('Invalid retained state document; source settings were preserved') from error
    if commands:
        documents.append((COMMANDS, 'definitions', commands))
    for owner, name, value in documents:
        owner.write(conn, name, value)
        if owner.read(conn, name) != value:
            raise MigrationError('Retained state document conversion was incomplete')
    conn.executemany('DELETE FROM settings WHERE key=?', [(row[0],) for row in rows])


def validate(conn):
    # Home could recreate the Vibe marker after C306. Its retirement is
    # checked with the ordinary marker after both writers have moved.
    if any(key not in HOME_SESSIONS for key, _ in _rows(conn)):
        raise MigrationError('Retired state documents remain in settings')


def install_home_sessions(conn, _context):
    for key, name in HOME_SESSIONS.items():
        row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        if row is None:
            continue
        # A later choice made while idle supersedes any session saved by C306.
        try:
            session = json.loads(row[0])
        except (TypeError, ValueError) as error:
            raise MigrationError('Invalid Home session marker') from error
        if session is None:
            HOME.clear(conn, name)
        else:
            HOME.write(conn, name, session)
        if HOME.read(conn, name) != session:
            raise MigrationError('Home session conversion was incomplete')
        conn.execute('DELETE FROM settings WHERE key=?', (key,))


def validate_home_sessions(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?)', tuple(HOME_SESSIONS)).fetchone():
        raise MigrationError('Retired Home session markers remain in settings')
