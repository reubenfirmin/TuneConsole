"""Rehearse the nine-trigger cutover and complete writers on a private library."""
from contextlib import closing
import json
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular
from yt_playlist.core.migrations import remove_playlist_and_playback_refresh_triggers as upgrade
from yt_playlist.repos import recommendation_invalidation, worker_settings
from yt_playlist.repos.content_preparation_state import REFRESH_REVISION


def test_actual_playlist_playback_upgrade_and_writers(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    with closing(store.conn) as conn:
        installed = conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
        assert installed <= 309
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:309])
            store.init_schema()
        tables = ('playlists', 'playlist_scopes', 'player_events', 'recordings', 'track_sources',
                  'play_events', 'listening_observations', 'playlist_items', 'account_albums',
                  'settings', 'content_refreshes', 'schema_changes')
        before = {table: list(map(tuple, conn.execute(f'SELECT * FROM {table}'))) for table in tables}
        triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        with monkeypatch.context() as target:
            target.setattr(regular, 'CHANGES', regular.CHANGES[:310])
            migrate(conn)
        remaining = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        assert triggers - remaining == set(upgrade.NAMES)
        assert (len(triggers), len(remaining)) == (315, 306)
        for table, values in before.items():
            after = list(map(tuple, conn.execute(f'SELECT * FROM {table}')))
            assert (after[:-1] if table == 'schema_changes' else after) == values
        store.init_schema()
        account = store.accounts.upsert_account('2249 lifecycle rehearsal', None, False)
        entries = [row[0] for row in conn.execute(
            'SELECT id FROM track_sources WHERE library_origin IS NOT NULL ORDER BY id LIMIT 500')]
        assert len(entries) == 500
        measurements = {}
        for implicit in (True, False):
            if implicit:
                with conn.atomic():
                    for sql in upgrade.predecessor(()):
                        conn.execute(sql)
            try:
                with monkeypatch.context() as trial:
                    if implicit:
                        trial.setattr(recommendation_invalidation, 'queue_refresh', lambda _conn: None)
                    costs = {}

                    def measure(name, operation, requests):
                        revision = worker_settings.number(conn, REFRESH_REVISION)
                        writes = conn.total_changes
                        steps = 0

                        def progress():
                            nonlocal steps
                            steps += 1000
                            return 0

                        conn.set_progress_handler(progress, 1000)
                        started = time.perf_counter()
                        try:
                            result = operation()
                        finally:
                            duration = time.perf_counter() - started
                            conn.set_progress_handler(None, 0)
                        delta = worker_settings.number(conn, REFRESH_REVISION) - revision
                        assert delta == requests
                        costs[name] = dict(seconds=duration, refresh_requests=delta,
                                           writes=conn.total_changes - writes, vm_steps_rounded_down=steps)
                        return result

                    repository = store.playlists.repository

                    def legacy_items(playlist):
                        # C309's item notification was already explicit. Retain
                        # it in the comparison while replacing only C310's new
                        # lifecycle notification with the restored triggers.
                        if conn.execute('SELECT 1 FROM playlists WHERE id=? AND device_generated=0',
                                        (playlist,)).fetchone():
                            worker_settings.increment(conn, REFRESH_REVISION)

                    def create(generated, empty):
                        with conn.atomic():
                            playlist = repository.create_device_playlist('Lifecycle rehearsal',
                                [] if empty else [(entry, None, None) for entry in entries],
                                generated=generated, account_id=account, allow_empty=True)
                            if implicit and not empty:
                                legacy_items(playlist)
                            return playlist

                    def retire(playlist):
                        with conn.atomic():
                            repository.remove_playlist(playlist)
                            if implicit:
                                legacy_items(playlist)

                    for generated in (False, True):
                        for empty in (False, True):
                            name = f'generated_{generated}_empty_{empty}'
                            playlist = measure('create_' + name, lambda: create(generated, empty),
                                (2 if generated or not empty else 1) if implicit else 1)
                            measure('retire_' + name, lambda: retire(playlist),
                                    2 if implicit and not generated else 1)
                            measure('retire_again_' + name, lambda: retire(playlist),
                                    1 if implicit and not generated else 0)
                    playlist = repository.create_device_playlist('Curation rehearsal', [], generated=True,
                                                                  allow_empty=True, account_id=account)
                    scope = conn.execute('SELECT playlist_scope_id FROM playlists WHERE id=?', (playlist,)).fetchone()[0]
                    measure('group', lambda: repository.set_playlist_group(scope, 'Favorites'), 1)
                    measure('group_again', lambda: repository.set_playlist_group(scope, 'Favorites'), 0)
                    measure('adopt', lambda: repository.adopt_generated_playlist(scope, 'Mine'), 1)
                    measure('description', lambda: repository.adopt_generated_playlist(scope, 'Description'), 0)
                    repository.remove_playlist(playlist)
                    for index, kind in enumerate(('track_exit', 'bye', 'ended', 'tick', 'state')):
                        at = 1700000000. + index + (10 if implicit else 20)
                        capture = f'2249-{implicit}-{kind}'
                        operation = lambda: store.player_events.record_player_event(account, kind, None,
                            100., 120., None, '{}', at, capture_id=capture)
                        measure(kind, operation, int(kind in ('track_exit', 'bye', 'ended')))
                        measure(kind + '_duplicate', operation, 0)
                    measurements['triggers' if implicit else 'repositories'] = costs
            finally:
                if implicit:
                    with conn.atomic():
                        upgrade.install(conn, None)
        before_revision = worker_settings.number(conn, REFRESH_REVISION)
        before_events = conn.execute('SELECT count(*) FROM player_events').fetchone()[0]
        with pytest.raises(RuntimeError, match='rollback'), conn.atomic():
            store.player_events.record_player_event(account, 'ended', None, 100., 120., None, '{}', 2.)
            assert worker_settings.number(conn, REFRESH_REVISION) == before_revision + 1
            raise RuntimeError('rollback')
        assert worker_settings.number(conn, REFRESH_REVISION) == before_revision
        assert conn.execute('SELECT count(*) FROM player_events').fetchone()[0] == before_events
        store.init_schema()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        report.update(installed_schema=installed, predecessor_schema=309, schema=310,
                      triggers_before=len(triggers), triggers_after=len(remaining),
                      existing_rows_preserved=True, queue_preserved=True, history_preserved=True,
                      rollback='passed', measurements=measurements,
                      comparison='complete committed writers; restored triggers and retained C309 item notification '
                                 'in the same transaction only in comparison trial')
        report_file('playlist-playback-refresh-actual.json').write_text(json.dumps(report, indent=2))
        print(json.dumps(report, indent=2))
