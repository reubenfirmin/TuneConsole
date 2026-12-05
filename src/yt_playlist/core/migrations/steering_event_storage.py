"""Move taste steering observations onto the existing player event stream."""
from ..schema_contract import MigrationError
from ..schema_inspection import definitions


PREVIOUS_NAME = 'record_session_taste_steering'
NAME = 'own_taste_steering_on_player_events'
RETIRED = 'taste_steering_observations'
RETIRED_INDEX = 'ix_taste_steering_at'
KIND = 'taste_steering'
_PREVIOUS_ACCOUNT = 'account_id INTEGER NOT NULL REFERENCES accounts(id)'
_ACCOUNT = ("account_id INTEGER REFERENCES accounts(id) "
            "CHECK(account_id IS NOT NULL OR kind='taste_steering')")
_COLUMNS = (
    'taste_axis_id INTEGER REFERENCES taste_axes(id)',
    'feedback_direction INTEGER',
    'feedback_source TEXT',
    "session_started_at REAL CHECK(kind<>'taste_steering' OR COALESCE("
    "taste_axis_id IS NOT NULL AND feedback_direction IN (-1,0,1) "
    "AND feedback_source IN ('mix_tapes','taste_genres') "
    'AND ((account_id IS NULL)=(session_started_at IS NULL)),0))',
)


def retired_change(*_args):
    """Keep the old ledger entry without creating storage on new upgrades."""


def predecessor_statement(statements):
    sql = next(sql for sql in statements if sql.startswith('CREATE TABLE player_events '))
    for column in reversed(_COLUMNS):
        sql = sql.replace(', ' + column, '', 1)
    return sql.replace(_ACCOUNT, _PREVIOUS_ACCOUNT, 1)


def install(conn, _context):
    for column in _COLUMNS:
        conn.execute(f'ALTER TABLE player_events ADD COLUMN {column}')

    # Pre-play steering has neither an account nor a session yet. Relax only
    # the account constraint for that kind without copying the playback log.
    sql = definitions(conn, ('player_events',))['player_events']
    if _PREVIOUS_ACCOUNT not in sql:
        raise MigrationError('Unexpected player event account constraint')
    schema_version = conn.execute('PRAGMA main.schema_version').fetchone()[0]
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute("UPDATE main.sqlite_schema SET sql=? WHERE type='table' AND name='player_events'",
                     (sql.replace(_PREVIOUS_ACCOUNT, _ACCOUNT, 1),))
        conn.execute(f'PRAGMA main.schema_version={schema_version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')

    if RETIRED in definitions(conn, (RETIRED,)):
        conn.execute(f'''INSERT INTO player_events(account_id, kind, at, taste_axis_id,
                            feedback_direction, feedback_source, session_started_at)
            SELECT account_id, ?, observed_at, axis_id, direction, source, session_started_at
            FROM {RETIRED} ORDER BY id''', (KIND,))
        conn.execute(f'DROP TABLE {RETIRED}')


def validate(conn):
    installed = definitions(conn, ('player_events', RETIRED, RETIRED_INDEX))
    if set(installed) != {'player_events'} or _ACCOUNT not in installed['player_events']:
        raise MigrationError('Taste steering does not use the player event stream')
