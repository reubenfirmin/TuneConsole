"""Installed local registrations cut over inside a private actual-library snapshot."""
from contextlib import closing
import json
from time import perf_counter

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.core.migrations.local_source_cutover import PREPARATION_KEY, REGISTRY_KEY, upgrade_registry
from yt_playlist.repos import local_sources, worker_settings
from yt_playlist.repos.local_sources import CONFIG_KEY


def test_installed_local_sources_preserve_identity_during_cutover():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        before = [tuple(row) for row in store.conn.execute(
            'SELECT id,recording_id,video_id,source_ref,source_type,local_id FROM track_sources ORDER BY id')]
        counts = {name: store.conn.execute(f'SELECT COUNT(*) FROM {name}').fetchone()[0]
                  for name in ('play_events', 'item_ratings', 'playlist_items')}
        registry = worker_settings.read(store.conn, REGISTRY_KEY)
        pending = registry is not None and worker_settings.read(store.conn, PREPARATION_KEY) != 'complete'
        legacy = upgrade_registry(json.loads(registry), 10) if pending else {}
        published = local_sources.load(store.conn, 10) if not pending else None
        started = perf_counter()
        store.init_schema()
        report['schema_ms'] = round((perf_counter() - started) * 1000, 2)
        after = [tuple(row) for row in store.conn.execute(
            'SELECT id,recording_id,video_id,source_ref,source_type,local_id FROM track_sources ORDER BY id')]
        previous_ids = {row[0] for row in before}
        previous = {row[0]: row for row in before}
        assert [(row[0], row[1], row[2]) for row in after if row[0] in previous_ids] == [
            (row[0], row[1], row[2]) for row in before]
        assert all(row[3] == previous[row[0]][3] for row in after
                   if row[0] in previous_ids and row[4] != 'local')
        assert all(row[3] is None for row in after if row[4] == 'local')
        # Older registries omitted unrecognised files from track_sources. They
        # acquire sources here without changing any existing source identity.
        added = [row for row in after if row[0] not in previous_ids]
        assert all(row[2] is None and row[3] is None and row[5] in legacy.get('files', {}) for row in added)
        assert counts == {name: store.conn.execute(f'SELECT COUNT(*) FROM {name}').fetchone()[0] for name in counts}
        current = store.tracks.load_local_music(12)
        if pending:
            assert current['files'] == legacy.get('files', {})
            assert current.get('missing_files', {}) == legacy.get('missing_files', {})
        else:
            assert current == published
        assert store.conn.execute('SELECT COUNT(*) FROM track_sources WHERE source_type IS NULL').fetchone()[0] == 0
        assert store.settings.get_setting(PREPARATION_KEY) is None
        assert store.settings.get_setting(REGISTRY_KEY) is None
        assert 'files' not in json.loads(store.settings.get_setting(CONFIG_KEY))
        for identity, row in current['files'].items():
            source = store.tracks.local_media_source(identity, 12)
            assert source['file'] == row['file'] and source['revision'] == row['revision']
        report.update(local_files=len(current['files']), sources=len(before), added_sources=len(added),
                      preserved_counts=counts, schema=store.conn.execute('SELECT MAX(version) FROM schema_changes').fetchone()[0])
        report_file('local-source-storage.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2))
