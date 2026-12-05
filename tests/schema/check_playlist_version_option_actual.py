"""Upgrade the private installed library and check playlist preservation."""
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.util.version_policy import VersionSelection


def test_playlist_option_retirement_preserves_installed_entries():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn) as conn:
        before = conn.execute('SELECT playlist_id,position,track_source_id '
                              'FROM playlist_items ORDER BY playlist_id,position,id').fetchall()
        store.init_schema()
        after = conn.execute('SELECT playlist_id,position,track_source_id '
                             'FROM playlist_items ORDER BY playlist_id,position,id').fetchall()
        assert after == before
        for table in ('playlist_scopes', 'playlists', 'road_trip_recipes'):
            assert 'allow_multiple_versions' not in {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
        memberships = store.tracks.version_policy()['confirmed_memberships']
        groups = {}
        for key, tokens in memberships.items():
            for token in tokens:
                groups.setdefault(token, []).append(key)
        first, second = next(iter(members[:2] for members in groups.values() if len(members) > 1))
        assert not VersionSelection(store.tracks.version_policy(), existing=[first]).permits(second)
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        report.update(playlist_entries=len(after), default_group_exclusion=True,
                      schema_change=conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0])
        report_file('playlist-version-retirement.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2))
