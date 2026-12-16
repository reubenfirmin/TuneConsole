"""Remove per-occurrence playlist source policy and pin columns."""
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import PLAYLIST_UNDO
from .drop_dead_schema_columns import _rewrite_table_sql

NAME = 'retire_playlist_item_source_choices'
OLD_POLICY_COL = "playback_source_policy TEXT CHECK(playback_source_policy IN ('auto','local','youtube'))"
OLD_PIN_COL = 'source_pin_id INTEGER REFERENCES track_sources(id)'


def predecessor(statements):
    """Restore the pre-C386 playback_source_policy and source_pin_id columns."""
    result = []
    for sql in statements:
        if sql.startswith(('CREATE TABLE playlist_items ', 'CREATE TABLE "playlist_items" ')):
            marker = 'recording_reference TEXT'
            if marker not in sql:
                raise MigrationError('Unexpected playlist_items table definition')
            sql = sql.replace(marker, f'{marker}, {OLD_POLICY_COL}, {OLD_PIN_COL}', 1)
        result.append(sql)
    return tuple(result)


def _active_undo_owners(conn):
    if not PLAYLIST_UNDO.available(conn):
        return ()
    return tuple(
        owner_id for (owner_id,) in conn.execute(
            "SELECT DISTINCT owner_id FROM collection_file_writes WHERE kind='playlist-undo' AND file_status='ready'"
        ).fetchall()
    )


def install(conn, _context):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(playlist_items)')}
    replacements = []
    if 'playback_source_policy' in columns:
        replacements.append((OLD_POLICY_COL, 'playback_source_policy TEXT'))
    if 'source_pin_id' in columns:
        replacements.append((OLD_PIN_COL, 'source_pin_id INTEGER'))
    if replacements:
        _rewrite_table_sql(conn, 'playlist_items', tuple(replacements))
    if 'playback_source_policy' in columns:
        conn.execute('ALTER TABLE playlist_items DROP COLUMN playback_source_policy')
    if 'source_pin_id' in columns:
        conn.execute('ALTER TABLE playlist_items DROP COLUMN source_pin_id')

    for owner_id in _active_undo_owners(conn):
        doc = PLAYLIST_UNDO.read(conn, owner_id)
        if not isinstance(doc, dict) or not isinstance(doc.get('entries'), list):
            continue
        entries = doc['entries']
        if any(isinstance(entry, (list, tuple)) and len(entry) > 4 for entry in entries):
            updated = {
                **doc,
                'entries': [
                    list(entry[:4]) if isinstance(entry, (list, tuple)) else entry
                    for entry in entries
                ],
            }
            PLAYLIST_UNDO.write(conn, owner_id, updated)


def validate(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(playlist_items)')}
    if columns & {'playback_source_policy', 'source_pin_id'}:
        raise MigrationError('Playlist item source choice columns remain')
