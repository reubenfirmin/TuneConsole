"""Remove saved playback restrictions without changing playlist occurrences."""
import json

from ..schema_contract import MigrationError


NAME = 'retire_playlist_source_pins'
COLUMNS = ("        youtube_source_id INTEGER REFERENCES track_sources(id),\n"
           "        source_policy TEXT CHECK(source_policy IN ('auto','local','youtube')),\n")
OLD_CHECK = ('CHECK((recording_id IS NULL)=(source_policy IS NULL) AND '
             '(recording_id IS NOT NULL OR (youtube_source_id IS NULL AND recording_reference IS NULL)))')
CHECK = 'CHECK(recording_id IS NOT NULL OR recording_reference IS NULL)'


def predecessor_sql(sql):
    return sql.replace('        ' + CHECK, COLUMNS + '        ' + OLD_CHECK, 1)


def install(conn, _context):
    sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='playlist_items'").fetchone()
    if sql.count(OLD_CHECK) != 1:
        raise MigrationError('Unexpected playlist source constraint')
    # Remove the cross-column constraint before SQLite drops its two columns.
    # All occurrence IDs, positions, and recording references remain in place.
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute("UPDATE sqlite_schema SET sql=? WHERE name='playlist_items'",
                     (sql.replace(OLD_CHECK, CHECK, 1),))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')
    conn.execute('ALTER TABLE playlist_items DROP COLUMN source_policy')
    conn.execute('ALTER TABLE playlist_items DROP COLUMN youtube_source_id')

    # There is one undo document per edited playlist. Keep its ordered
    # occurrence snapshot, discarding only the two retired fields.
    for playlist_id, raw in conn.execute('SELECT id,edit_undo FROM playlists WHERE edit_undo IS NOT NULL').fetchall():
        undo = json.loads(raw)
        undo['entries'] = [entry[:4] for entry in undo['entries']]
        conn.execute('UPDATE playlists SET edit_undo=? WHERE id=?', (json.dumps(undo), playlist_id))


def validate(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(playlist_items)')}
    if columns & {'source_policy', 'youtube_source_id'}:
        raise MigrationError('Playlist source pins remain')
