"""Move playback occurrence lists and steering context to files."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import PLAYBACK
from .drop_dead_schema_columns import _rewrite_table_sql

NAME = 'playback_document_files'
VIDEOS = "playback_video_ids TEXT CHECK(playback_video_ids IS NULL OR (json_valid(playback_video_ids) AND json_type(playback_video_ids)='array'))"
FIRST = """first_sounds TEXT CHECK(first_sounds IS NULL OR
        (status='reserved' AND launch_ids='[]' AND
         json_type(first_sounds) IS 'object' AND json_extract(first_sounds,'$.episode_id') IS id))"""
ACTIVE = "first_sounds_active INTEGER NOT NULL DEFAULT 0 CHECK(first_sounds_active IN (0,1) AND (first_sounds_active=0 OR (status='reserved' AND launch_ids='[]')))"
OLD_INDEX = 'CREATE UNIQUE INDEX uq_first_sounds_checkpoint ON radio_sessions((1)) WHERE first_sounds IS NOT NULL'
NEW_INDEX = OLD_INDEX.replace('first_sounds IS NOT NULL', 'first_sounds_active=1')


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith(('CREATE TABLE albums (', 'CREATE TABLE "albums" (')):
            sql = sql.replace('playback_started_at IS NULL)', 'playback_started_at IS NULL AND playback_video_ids IS NULL)')
            start = sql.index('(') + 1
            sql = sql[:start] + VIDEOS + ',' + sql[start:]
        elif sql.startswith('CREATE TABLE radio_sessions ('):
            sql = sql.replace(ACTIVE, FIRST)
        elif sql == NEW_INDEX:
            sql = OLD_INDEX
        elif sql.startswith('CREATE TRIGGER album_playback_scope_update '):
            sql = sql.replace('playback_started_at,playback_revision', 'playback_started_at,playback_video_ids,playback_revision')
        result.append(sql)
    return tuple(result)


def install(conn, _context):
    for identity, raw in list(conn.execute('SELECT id,playback_video_ids FROM albums WHERE playback_video_ids IS NOT NULL')):
        _publish(conn, f'album:{identity}', raw)
    for identity, raw in list(conn.execute('SELECT id,first_sounds FROM radio_sessions WHERE first_sounds IS NOT NULL')):
        _publish(conn, f'first-sounds:{identity}', raw)
    for identity, raw in list(conn.execute("SELECT id,payload FROM player_events WHERE kind='taste_steering' AND payload IS NOT NULL")):
        _publish(conn, f'steering:{identity}', raw)
    conn.execute("UPDATE player_events SET payload=NULL WHERE kind='taste_steering' AND payload IS NOT NULL")
    _rewrite_table_sql(conn, 'albums', ((' AND playback_video_ids IS NULL', ''),))
    conn.execute('ALTER TABLE albums DROP COLUMN playback_video_ids')
    conn.execute('DROP INDEX uq_first_sounds_checkpoint')
    _rewrite_table_sql(conn, 'radio_sessions', ((FIRST, 'first_sounds TEXT'),))
    conn.execute('ALTER TABLE radio_sessions ADD COLUMN ' + ACTIVE)
    conn.execute('UPDATE radio_sessions SET first_sounds_active=1 WHERE first_sounds IS NOT NULL')
    conn.execute('ALTER TABLE radio_sessions DROP COLUMN first_sounds')
    conn.execute(NEW_INDEX)
    # UPDATE OF accepts absent column names; remove the superseded name too.
    row = conn.execute("SELECT sql FROM sqlite_schema WHERE name='album_playback_scope_update'").fetchone()
    conn.execute('DROP TRIGGER album_playback_scope_update')
    conn.execute(row[0].replace('playback_started_at,playback_video_ids,playback_revision', 'playback_started_at,playback_revision'))


def _publish(conn, name, raw):
    value = json.loads(raw)
    PLAYBACK.write(conn, name, value)
    if PLAYBACK.read(conn, name) != value:
        raise MigrationError('Playback document conversion was incomplete')


def validate(conn):
    for table, column in (('albums', 'playback_video_ids'), ('radio_sessions', 'first_sounds')):
        if column in {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}:
            raise MigrationError('Playback document remains in SQLite')
    if ('payload' in {r[1] for r in conn.execute('PRAGMA table_info(player_events)')}
            and conn.execute("SELECT 1 FROM player_events WHERE kind='taste_steering' AND payload IS NOT NULL LIMIT 1").fetchone()):
        raise MigrationError('Steering context remains in SQLite')
