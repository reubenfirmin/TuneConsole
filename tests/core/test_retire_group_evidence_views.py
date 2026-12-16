"""The last group-root cutover preserves recommendation custody and saved facts."""
import json
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core.migrations import retire_group_evidence_views


def test_retirement_removes_group_roots_but_keeps_other_manifest_data():
    conn = sqlite3.connect(':memory:')
    conn.executescript('''
        CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE collection_file_writes(display_key TEXT,display_manifest TEXT);
        CREATE VIEW prepared_display_manifests(key,value) AS
            SELECT display_key,display_manifest FROM collection_file_writes;
        CREATE VIEW group_evidence_contexts AS SELECT key FROM settings;
        CREATE VIEW retained_group_evidence AS SELECT key FROM settings;
        INSERT INTO settings VALUES('musical_group_evidence:pending:reader','[]'),
                                   ('saved_choice','kept');
    ''')
    manifest = {'id': 4, 'group_roots': [[1, 'prepared', 'old']],
                'recommendation_roots': [['context', 'prepared', 'current', 7]]}
    conn.execute('INSERT INTO collection_file_writes VALUES(?,?)',
                 ('prepared_home:album_prepared', json.dumps(manifest)))

    retire_group_evidence_views.install(conn, None)
    retire_group_evidence_views.validate(conn)

    assert json.loads(conn.execute('SELECT value FROM prepared_display_manifests').fetchone()[0]) == {
        'id': 4, 'recommendation_roots': manifest['recommendation_roots']}
    assert conn.execute("SELECT value FROM settings WHERE key='saved_choice'").fetchone()[0] == 'kept'
