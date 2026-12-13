"""Drop retired migration-only columns and simplify their dependent rules."""
import re

from ..schema_contract import MigrationError
from . import optimize_schema_views

NAME = 'drop_dead_schema_columns'

_OBJECT = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|TRIGGER|INDEX) ["`]?([^\s("`]+)')

VIBE_HEAD_TRIGGER = (
    'CREATE TRIGGER vibe_accuracy_head AFTER UPDATE OF joint_head ON vibe_definitions '
    'WHEN NEW.joint_head IS NOT OLD.joint_head '
    'BEGIN UPDATE rec_vibe_pending SET accuracy_revision=accuracy_revision+1 WHERE position=0; END'
)

OLD_VIBE_HEAD_TRIGGER = (
    'CREATE TRIGGER vibe_accuracy_head AFTER UPDATE OF joint_head,joint_outcome ON vibe_definitions '
    'WHEN NEW.joint_head IS NOT OLD.joint_head OR NEW.joint_outcome IS NOT OLD.joint_outcome '
    'BEGIN UPDATE rec_vibe_pending SET accuracy_revision=accuracy_revision+1 WHERE position=0; END'
)

_ACTION_IDENTITY_OLD = ' OR NEW.parent_action_id IS NOT OLD.parent_action_id'

_ACTIONS_FK_OLD = 'parent_action_id INTEGER REFERENCES actions(id),'
_ACTIONS_FK_STRIPPED = 'parent_action_id INTEGER,'
_ACTIONS_CHECK_OLD = '\n CHECK(parent_action_id IS NULL OR parent_action_id<>id),'

_FEEDBACK_CHECK_OLD = (
    '\n CHECK((account_id IS NOT NULL AND legacy_author_unknown=0) '
    'OR (account_id IS NULL AND legacy_author_unknown=1)),'
)

_PLAYLISTS_MODE_CHECK_OLD = (
    'mode_picked_at REAL CHECK(\n'
    '        (mode_picked_at IS NULL AND picked_mode_id IS NULL '
    'AND picked_legacy_mode_id IS NULL AND picked_ranker IS NULL)\n'
    '        OR (mode_picked_at IS NOT NULL AND ((picked_mode_id IS NULL)<>(picked_legacy_mode_id IS NULL))))'
)

_PLAYLISTS_MODE_CHECK_NEW = (
    'mode_picked_at REAL CHECK(\n'
    '        (mode_picked_at IS NULL AND picked_mode_id IS NULL AND picked_ranker IS NULL)\n'
    '        OR (mode_picked_at IS NOT NULL AND picked_mode_id IS NOT NULL))'
)

_ALBUM_TRACKS_OLD_POSITIONS = optimize_schema_views.ALBUM_TRACKS_OBSERVED_POSITIONS
_ALBUM_TRACKS_NEW_POSITIONS = 'NULL,NULL,NULL'

DROPPED_COLUMNS = {
    'vibe_definitions': ('joint_outcome',),
    'actions': ('parent_action_id',),
    'album_feedback': ('legacy_author_unknown',),
    'playlists': ('picked_legacy_mode_id',),
    'album_item_observations': ('captured_position', 'captured_disc_number', 'captured_track_number'),
}


def predecessor(statements):
    """Restore retired columns and their dependent rules before C295."""
    result = []
    for sql in statements:
        name = _OBJECT.match(sql).group(1)
        if name == 'vibe_definitions' and 'joint_outcome' not in sql:
            sql = sql.replace(
                ') WITHOUT ROWID',
                ", joint_outcome TEXT CHECK(joint_outcome IS NULL OR json_type(joint_outcome) IS 'object')"
                ') WITHOUT ROWID',
                1,
            )
        elif name == 'vibe_accuracy_head':
            sql = OLD_VIBE_HEAD_TRIGGER
        elif name == 'actions' and 'parent_action_id' not in sql:
            sql = sql.replace(
                ' undo_of_action_id INTEGER REFERENCES actions(id),',
                ' ' + _ACTIONS_FK_OLD + '\n undo_of_action_id INTEGER REFERENCES actions(id),',
                1,
            )
            sql = sql.replace(
                '\n CHECK(undo_of_action_id IS NULL OR undo_of_action_id<>id),',
                _ACTIONS_CHECK_OLD + '\n CHECK(undo_of_action_id IS NULL OR undo_of_action_id<>id),',
                1,
            )
        elif name == 'action_identity' and 'parent_action_id' not in sql:
            sql = sql.replace(
                ' OR NEW.undo_of_action_id IS NOT OLD.undo_of_action_id',
                _ACTION_IDENTITY_OLD + ' OR NEW.undo_of_action_id IS NOT OLD.undo_of_action_id',
                1,
            )
        elif name == 'album_feedback' and 'legacy_author_unknown' not in sql:
            sql = sql.replace(
                ' queued_feedback INTEGER',
                '\n legacy_author_unknown INTEGER NOT NULL DEFAULT 0 CHECK(legacy_author_unknown IN (0,1)),'
                ' queued_feedback INTEGER',
                1,
            )
            sql = sql.replace(
                '\n CHECK(withdrawn_at IS NULL OR withdrawn_at>=created_at)',
                _FEEDBACK_CHECK_OLD + '\n CHECK(withdrawn_at IS NULL OR withdrawn_at>=created_at)',
                1,
            )
        elif name == 'playlists' and 'picked_legacy_mode_id' not in sql:
            sql = sql.replace(
                ' picked_ranker TEXT,',
                ' picked_legacy_mode_id INTEGER, picked_ranker TEXT,',
                1,
            )
            sql = sql.replace(_PLAYLISTS_MODE_CHECK_NEW, _PLAYLISTS_MODE_CHECK_OLD, 1)
        elif name == 'album_item_observations' and 'captured_position' not in sql:
            sql = sql.replace(
                '    CHECK(entry_id IS NOT NULL',
                '    captured_position INTEGER,\n'
                '    captured_disc_number INTEGER,\n'
                '    captured_track_number INTEGER,\n'
                '    CHECK(entry_id IS NOT NULL',
                1,
            )
        elif name == 'album_tracks' and _ALBUM_TRACKS_NEW_POSITIONS in sql:
            sql = sql.replace(
                f'{_ALBUM_TRACKS_NEW_POSITIONS},0,i.provider',
                f'{_ALBUM_TRACKS_OLD_POSITIONS},0,i.provider',
                1,
            )
        result.append(sql)
    return tuple(result)


def _rewrite_table_sql(conn, table, replacements):
    row = conn.execute("SELECT sql FROM main.sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone()
    if row is None:
        raise MigrationError(f'Missing table for column retirement: {table}')
    sql = row[0]
    for old, new in replacements:
        if sql.count(old) != 1:
            raise MigrationError(f'Unexpected table declaration for {table}')
        sql = sql.replace(old, new, 1)
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute("UPDATE main.sqlite_schema SET sql=? WHERE type='table' AND name=?", (sql, table))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')


def install(conn, _context):
    if conn.execute('SELECT 1 FROM actions WHERE parent_action_id IS NOT NULL LIMIT 1').fetchone():
        raise MigrationError('Cannot drop populated actions.parent_action_id')
    if conn.execute('SELECT 1 FROM playlists WHERE picked_legacy_mode_id IS NOT NULL LIMIT 1').fetchone():
        raise MigrationError('Cannot drop populated playlists.picked_legacy_mode_id')

    # 1. vibe_definitions.joint_outcome
    conn.execute('DROP TRIGGER vibe_accuracy_head')
    conn.execute(VIBE_HEAD_TRIGGER)
    conn.execute('ALTER TABLE vibe_definitions DROP COLUMN joint_outcome')

    # 2. album_item_observations.captured_*
    album_tracks_row = conn.execute(
        "SELECT sql FROM main.sqlite_schema WHERE type='view' AND name='album_tracks'"
    ).fetchone()
    if album_tracks_row is None or album_tracks_row[0].count(_ALBUM_TRACKS_OLD_POSITIONS) != 1:
        raise MigrationError('Unexpected album_tracks view definition')
    conn.execute('DROP VIEW album_tracks')
    conn.execute(album_tracks_row[0].replace(_ALBUM_TRACKS_OLD_POSITIONS, _ALBUM_TRACKS_NEW_POSITIONS, 1))
    for col in DROPPED_COLUMNS['album_item_observations']:
        conn.execute(f'ALTER TABLE album_item_observations DROP COLUMN {col}')

    # 3. actions.parent_action_id
    action_id_row = conn.execute(
        "SELECT sql FROM main.sqlite_schema WHERE type='trigger' AND name='action_identity'"
    ).fetchone()
    if action_id_row is None or action_id_row[0].count(_ACTION_IDENTITY_OLD) != 1:
        raise MigrationError('Unexpected action_identity trigger definition')
    conn.execute('DROP TRIGGER action_identity')
    conn.execute(action_id_row[0].replace(_ACTION_IDENTITY_OLD, '', 1))
    _rewrite_table_sql(conn, 'actions', (
        (_ACTIONS_FK_OLD, _ACTIONS_FK_STRIPPED),
        (_ACTIONS_CHECK_OLD, ''),
    ))
    conn.execute('ALTER TABLE actions DROP COLUMN parent_action_id')

    # 4. album_feedback.legacy_author_unknown (keep account_id nullable)
    _rewrite_table_sql(conn, 'album_feedback', ((_FEEDBACK_CHECK_OLD, ''),))
    conn.execute('ALTER TABLE album_feedback DROP COLUMN legacy_author_unknown')

    # 5. playlists.picked_legacy_mode_id
    _rewrite_table_sql(conn, 'playlists', ((_PLAYLISTS_MODE_CHECK_OLD, _PLAYLISTS_MODE_CHECK_NEW),))
    conn.execute('ALTER TABLE playlists DROP COLUMN picked_legacy_mode_id')

    if conn.execute('PRAGMA foreign_key_check').fetchone():
        raise MigrationError('Dropping retired columns left an invalid foreign key')


def validate(conn):
    for table, cols in DROPPED_COLUMNS.items():
        present = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
        remaining = [col for col in cols if col in present]
        if remaining:
            raise MigrationError(f'Retired column remains: {table}.{remaining[0]}')
    head = conn.execute(
        "SELECT sql FROM main.sqlite_schema WHERE type='trigger' AND name='vibe_accuracy_head'"
    ).fetchone()
    removed = conn.execute("SELECT 1 FROM schema_changes WHERE name='remove_vibe_accuracy_triggers'").fetchone()
    if (head is None and not removed) or (head is not None and 'joint_outcome' in head[0]):
        raise MigrationError('vibe_accuracy_head still references joint_outcome')
    ident = conn.execute(
        "SELECT sql FROM main.sqlite_schema WHERE type='trigger' AND name='action_identity'"
    ).fetchone()
    removed = conn.execute("SELECT 1 FROM schema_changes WHERE name='remove_action_recovery_guards'").fetchone()
    if (ident is None and not removed) or (ident is not None and 'parent_action_id' in ident[0]):
        raise MigrationError('action_identity still references parent_action_id')
