"""Keep paid request identities in the existing album description ledger."""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions


NAME = 'album_description_attempts'
TABLE = 'album_description_requests'
OLD_POLICY_INDEX = 'ix_album_description_policy'
ALBUM_INDEX = 'ix_album_description_album'
OWNER_TRIGGER = 'album_description_owner_immutable'
_FOREIGN_KEY = 'prompt_key TEXT REFERENCES recommendation_policies(version)'


def install(conn, _context):
    conn.execute(f'ALTER TABLE {TABLE} RENAME COLUMN policy_version TO prompt_key')
    conn.execute(f'DROP INDEX {OLD_POLICY_INDEX}')
    sql = definitions(conn, (TABLE,))[TABLE]
    if sql.count(_FOREIGN_KEY) != 1:
        raise MigrationError('Unexpected album description policy constraint')

    # Only the foreign-key declaration changes. Keep the paid rows, their IDs,
    # and their usage references in place while SQLite reloads the definition.
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute('UPDATE main.sqlite_schema SET sql=? WHERE type=\'table\' AND name=?',
                     (sql.replace(_FOREIGN_KEY, 'prompt_key TEXT', 1), TABLE))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')
    if conn.execute(f'PRAGMA foreign_key_check({TABLE})').fetchone():
        raise MigrationError('Album description usage has an invalid reference')


def validate(conn):
    installed = definitions(conn, (TABLE, OLD_POLICY_INDEX, ALBUM_INDEX, OWNER_TRIGGER))
    removed = conn.execute("SELECT 1 FROM schema_changes WHERE name='remove_paid_description_guards'").fetchone()
    expected = {TABLE, ALBUM_INDEX} if removed else {TABLE, ALBUM_INDEX, OWNER_TRIGGER}
    if (set(installed) != expected
            or 'prompt_key TEXT' not in installed[TABLE] or _FOREIGN_KEY in installed[TABLE]):
        raise MigrationError('Album description attempt storage is missing')
