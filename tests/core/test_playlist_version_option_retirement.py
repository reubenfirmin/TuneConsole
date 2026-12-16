"""Retiring the playlist option preserves saved occurrences and undo."""
import json
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core import collection_recovery, destination_schema
from yt_playlist.repos import collection_documents
from yt_playlist.core.migrations import playlist_version_option_retirement as retirement
from yt_playlist.core.migrations import playlist_undo_files, recipe_selection_files


def test_retirement_preserves_occurrences_and_undo(tmp_path):
    conn = sqlite3.connect(tmp_path / 'installed.db')
    conn.execute('PRAGMA foreign_keys=ON')
    try:
        statements = recipe_selection_files.predecessor(playlist_undo_files.predecessor(destination_schema.statements()))
        for statement in statements:
            table = next((name for name in retirement.TABLES
                          if statement.startswith(f'CREATE TABLE {name} (') or
                          (name == 'playlists' and 'CREATE TABLE "playlists" (' in statement)), None)
            conn.execute(retirement.predecessor_sql(table, statement) if table else statement)
        recording = conn.execute("INSERT INTO recordings(identity_key,title,artist,provisional,created_at) "
                                 "VALUES ('song','Song','Artist',0,1) RETURNING id").fetchone()[0]
        source = conn.execute("INSERT INTO track_sources(recording_id,video_id,title,artist,source_type) "
                              "VALUES (?,'video','Song','Artist','youtube') RETURNING id", (recording,)).fetchone()[0]
        undo = {'title': 'Earlier title', 'allow_multiple': True, 'items': [{'source_id': source}]}
        pid = conn.execute('INSERT INTO playlists(title,track_count,content_hash,first_seen,last_seen,last_changed,'
                           'allow_multiple_versions,device_generated,edit_undo) VALUES (?,1,?,1,1,1,1,1,?) RETURNING id',
                           ('Saved playlist', 'unchanged', json.dumps(undo))).fetchone()[0]
        conn.execute('INSERT INTO playlist_items(playlist_id,position,track_source_id,recording_id,'
                     'recording_reference) VALUES (?,0,?,?,?)',
                     (pid, source, recording, str(recording)))
        recipe = {'model': 'cluster', 'version_policy': {'allow_multiple': True,
                  'membership_revision': '7'}, 'tracks': ['song']}
        recipe_reference = collection_documents.publish(conn, 'playlist-recipe', 11, recipe)
        conn.execute('INSERT INTO playlist_scopes(id,kind,recipe_id,recipe_revision,recipe_created_at,'
                     'recipe_recovery_filename,recipe_recovery_digest,recipe_recovery_bytes,recipe_facets,'
                     "allow_multiple_versions) VALUES ('@playlist:1','app',11,?,1,?,?,?,'[]',1)",
                     ('a' * 32, *recipe_reference))
        draft = {'picked': ['song'], 'version_policy': {'allow_multiple': True,
                 'confirmed_memberships': {'song': ['work']}}}
        draft_reference = collection_documents.publish(conn, 'road-trip-draft', 'draft-1', draft)
        conn.execute('INSERT INTO road_trip_recipes(name,own_pct,target_minutes,created_at,updated_at,'
                     'draft_id,draft_revision,draft_state,draft_updated_at,recovery_filename,recovery_digest,'
                     "recovery_bytes,draft_selections,allow_multiple_versions) VALUES ('Trip',50,60,1,1,"
                     "'draft-1','revision','ready',1,?,?,?,'[]',1)", draft_reference)
        entries = conn.execute('SELECT * FROM playlist_items').fetchall()
        retirement.install(conn, None)
        retirement.validate(conn)
        assert conn.execute('SELECT * FROM playlist_items').fetchall() == entries
        assert json.loads(conn.execute('SELECT edit_undo FROM playlists WHERE id=?', (pid,)).fetchone()[0]) == {
            'title': 'Earlier title', 'items': [{'source_id': source}]}
        recipe_row = conn.execute('SELECT recipe_recovery_filename,recipe_recovery_digest,recipe_recovery_bytes '
                                  'FROM playlist_scopes WHERE recipe_id=11').fetchone()
        assert collection_recovery.read(*recipe_row, kind='playlist-recipe', owner=11) == {
            'model': 'cluster', 'version_policy': {'membership_revision': '7'}, 'tracks': ['song']}
        draft_row = conn.execute('SELECT recovery_filename,recovery_digest,recovery_bytes '
                                 "FROM road_trip_recipes WHERE draft_id='draft-1'").fetchone()
        assert collection_recovery.read(*draft_row, kind='road-trip-draft', owner='draft-1') == {
            'picked': ['song'], 'version_policy': {'confirmed_memberships': {'song': ['work']}}}
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    finally:
        conn.close()
