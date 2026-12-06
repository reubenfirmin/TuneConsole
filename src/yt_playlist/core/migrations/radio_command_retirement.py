"""Retire native Radio write receipts while preserving saved queue ownership."""
from ..schema_contract import MigrationError

NAME = 'radio_command_retirement'
INDEX = 'uq_radio_seeded_recovery'
OPERATION = """operation_json TEXT CONSTRAINT radio_operation_revision CHECK (
    operation_json IS NULL OR (
        json_valid(operation_json)
        AND json_type(operation_json,'$.session_revision') IS 'integer'
        AND json_extract(operation_json,'$.session_revision') IS revision
        AND json_extract(operation_json,'$.kind') IS NOT NULL
        AND json_extract(operation_json,'$.kind') IN ('append','replacement')
        AND json_type(operation_json,'$.lists') IS 'array'
    )
)"""
SEEDED = """seeded_recovery TEXT CHECK(seeded_recovery IS NULL OR (
   json_valid(seeded_recovery) AND json_type(seeded_recovery)='object'
   AND json_extract(seeded_recovery,'$.episode_id') IS id
   AND json_type(seeded_recovery,'$.launch_id') IS 'text'))"""


def predecessor(statements):
    """Describe installed receipt columns only at the schema upgrade boundary."""
    result = []
    for sql in statements:
        if sql.startswith('CREATE TABLE radio_sessions (') and 'operation_json' not in sql:
            sql = sql.replace('CHECK(selected IN (0,1)),',
                              'CHECK(selected IN (0,1)), ' + OPERATION + ',', 1)
            sql = sql.replace('first_sounds TEXT', SEEDED + ', first_sounds TEXT', 1)
            sql = sql.replace("status='reserved' AND launch_ids='[]' AND",
                              "status='reserved' AND launch_ids='[]' AND seeded_recovery IS NULL AND", 1)
            sql = sql.replace('AND selected=0', 'AND selected=0 AND operation_json IS NULL', 1)
        result.append(sql)
    if not any(sql.startswith('CREATE UNIQUE INDEX ' + INDEX + ' ') for sql in result):
        result.append('CREATE UNIQUE INDEX ' + INDEX +
                      ' ON radio_sessions((1)) WHERE seeded_recovery IS NOT NULL')
    return tuple(result)


def install(conn, _context):
    sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='radio_sessions'").fetchone()
    # Remove cross-column CHECK references before SQLite physically drops the
    # two receipt columns. Saved sessions, queue rows, launch IDs and First
    # Sounds retain their existing row identities and foreign-key references.
    for reference in (' AND seeded_recovery IS NULL', ' AND operation_json IS NULL'):
        if sql.count(reference) != 1:
            raise MigrationError('Unexpected Radio receipt constraint')
        sql = sql.replace(reference, '', 1)
    conn.execute('DROP INDEX ' + INDEX)
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute("UPDATE sqlite_schema SET sql=? WHERE name='radio_sessions'", (sql,))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')
    conn.execute('ALTER TABLE radio_sessions DROP COLUMN operation_json')
    conn.execute('ALTER TABLE radio_sessions DROP COLUMN seeded_recovery')


def validate(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(radio_sessions)')}
    if {'operation_json', 'seeded_recovery'} & columns:
        raise MigrationError('Native Radio receipt storage remains installed')
    if conn.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (INDEX,)).fetchone():
        raise MigrationError('Native Radio recovery index remains installed')


def project_native_queue(state, rows):
    """Read committed old-format queue membership for its one-time import."""
    original = [*state.get('tracks', []), *state.get('initial_tracks', [])]
    if state.get('pending'):
        original.append(state['pending'])
    current, initial = [], []
    for row in rows:
        if row['state'] == 'pending':
            continue
        track = dict(original[row['position']])
        track.update(video_id=row['video_id'], recording_id=row['recording_id'], key=row['identity_key'])
        (initial if row['state'] == 'initial' else current).append(track)
    state['tracks'] = current
    if 'initial_tracks' in state:
        state['initial_tracks'] = initial
