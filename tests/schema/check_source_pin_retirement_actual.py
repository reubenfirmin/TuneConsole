"""Exercise source-pin removal on a private actual-library snapshot."""
import json
from contextlib import closing

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store


def test_source_pin_retirement_preserves_actual_playlists():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    database = Store(path)
    with closing(database.conn) as conn:
        columns = 'id,playlist_id,position,track_source_id,recording_id,recording_reference'
        before = [tuple(row) for row in conn.execute(f'SELECT {columns} FROM playlist_items ORDER BY id')]
        history = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
        database.init_schema()
        assert [tuple(row) for row in conn.execute(f'SELECT {columns} FROM playlist_items ORDER BY id')] == before
        assert not ({'youtube_source_id', 'source_policy'} &
                    {row[1] for row in conn.execute('PRAGMA table_info(playlist_items)')})
        assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')][:len(history)] == history
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        database.init_schema()
        report.update(playlist_entries_preserved=len(before),
                      schema=conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0])
    report_file('source-pin-retirement.json').write_text(json.dumps(report, indent=2) + '\n')
