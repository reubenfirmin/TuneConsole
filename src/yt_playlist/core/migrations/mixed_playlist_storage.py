"""Extend existing playlist and ordered membership storage to device playlists."""

from .. import destination_schema
from ..schema_contract import MigrationError
from . import playlist_mirror_storage, playlist_occurrence_uniqueness, source_pin_retirement


NAME = 'mixed_playlist_occurrences'
TABLES = ('playlists', 'playlist_items')
OWNER_TRIGGERS = ('playlist_items_active_owner_insert', 'playlist_items_active_owner_update')


def install(conn, _context):
    # Playlist IDs are referenced by other owners. Its existing storage layout
    # stays in place while the account constraint admits device playlists.
    conn.execute('ALTER TABLE playlists ADD COLUMN allow_multiple_versions INTEGER NOT NULL DEFAULT 0 '
                 'CHECK(allow_multiple_versions IN (0,1))')
    conn.execute("ALTER TABLE playlists ADD COLUMN edit_undo TEXT CHECK(json_type(edit_undo) IS 'object' "
                 "OR edit_undo IS NULL)")
    conn.execute('ALTER TABLE playlists ADD COLUMN device_generated INTEGER NOT NULL DEFAULT 0 '
                 'CHECK(device_generated IN (0,1))')
    sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='playlists'").fetchone()
    constraint = (" AND (is_current=0 OR account_id IS NOT NULL)")
    if constraint not in sql:
        raise MigrationError('Unexpected playlist membership constraint')
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute("UPDATE sqlite_schema SET sql=? WHERE name='playlists'", (sql.replace(constraint, '', 1),))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')

    # The existing PK disallows a repeated source. Replace that same table
    # inside the upgrade transaction, preserving positions and row identities.
    attached = {row[0]: row[1] for row in conn.execute(
        "SELECT name,sql FROM sqlite_schema WHERE tbl_name='playlist_items' AND type IN ('index','trigger') "
        'AND sql IS NOT NULL')}
    dest = {
        sql.split()[3 if sql.startswith("CREATE UNIQUE INDEX ") else 2].strip('"'): sql
        for sql in destination_schema.statements()
    }
    legacy, = conn.execute('PRAGMA legacy_alter_table').fetchone()
    conn.execute('PRAGMA legacy_alter_table=ON')
    try:
        conn.execute('ALTER TABLE playlist_items RENAME TO playlist_items_before_occurrences')
        # This earlier upgrade must rebuild its historical layout, even when
        # the compiled destination contains columns added by a later change.
        item_sql = playlist_mirror_storage.before_item_columns(dest['playlist_items'])
        conn.execute(source_pin_retirement.predecessor_sql(item_sql))
        conn.execute('INSERT INTO playlist_items(id,playlist_id,track_source_id,position) '
                     'SELECT rowid,playlist_id,track_source_id,position FROM playlist_items_before_occurrences')
        conn.execute('DROP TABLE playlist_items_before_occurrences')
    finally:
        conn.execute(f'PRAGMA legacy_alter_table={legacy}')
    for name, statement in attached.items():
        if name in OWNER_TRIGGERS:
            from . import remove_domain_integrity_guards
            base_sql = dest.get(name) or remove_domain_integrity_guards.PREDECESSOR_TRIGGERS[name]
            statement = base_sql.replace(playlist_mirror_storage.OWNER_GUARD,
                                         playlist_mirror_storage.OLD_OWNER_GUARD, 1)
        conn.execute(statement)
    # This uniqueness constraint belongs to the C233 layout. The current
    # destination has removed it, so it cannot be sourced from that schema.
    conn.execute(playlist_occurrence_uniqueness.PREDECESSOR_SQL)


def validate(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(playlist_items)')}
    if not {'id', 'recording_id', 'recording_reference'} <= columns:
        raise MigrationError('Playlist occurrences are missing')
