"""Rehearse C309 and compare complete writers on a private actual library."""
from contextlib import closing
import json
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular
from yt_playlist.core.migrations import remove_recommendation_input_triggers as upgrade
from yt_playlist.repos import album_tracklists, recommendation_invalidation, worker_settings
from yt_playlist.repos.content_preparation_state import REFRESH_REVISION


def test_actual_library_upgrade_and_repository_refresh_cost(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    with closing(store.conn) as conn:
        installed = conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
        assert installed <= 308, 'Select a baseline captured before C309'
        with monkeypatch.context() as previous:
            previous.setattr(regular, 'CHANGES', regular.CHANGES[:308])
            store.init_schema()
        tables = ('recordings', 'track_sources', 'play_events', 'listening_observations',
                  'playlist_items', 'account_albums', 'album_track_occurrences', 'settings')
        before = {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table}')]
                  for table in tables}
        history = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
        pending = [tuple(row) for row in conn.execute(
            'SELECT identity_key,revision,position FROM content_refreshes ORDER BY position,identity_key')]
        triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        with monkeypatch.context() as target:
            target.setattr(regular, 'CHANGES', regular.CHANGES[:309])
            migrate(conn)
        remaining = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        assert triggers - remaining == set(upgrade.NAMES)
        assert len(remaining) == 315
        assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')][:-1] == history
        assert [tuple(row) for row in conn.execute(
            'SELECT identity_key,revision,position FROM content_refreshes ORDER BY position,identity_key')] == pending
        for table in tables:
            assert [tuple(row) for row in conn.execute(f'SELECT * FROM {table}')] == before[table]
        store.init_schema()
        account = store.accounts.upsert_account('2249 refresh rehearsal', None, False)
        subjects = [tuple(row) for row in conn.execute('''
            SELECT r.identity_key,r.id,min(s.id) FROM recordings r JOIN track_sources s ON s.recording_id=r.id
            WHERE r.redirect_recording_id IS NULL GROUP BY r.id ORDER BY r.id LIMIT 500''')]
        albums = [row[0] for row in conn.execute(
            'SELECT id FROM albums WHERE current_tracklist_id IS NOT NULL ORDER BY id LIMIT 100')]
        assert len(subjects) == 500 and len(albums) == 100
        partial_album = store.collection.repository.ensure_album_identity('2249-partial-rehearsal')
        initial_flags = [tuple(row) for row in conn.execute(
            'SELECT id,has_saved_source,has_eligible_listen,in_collection_album FROM recordings ORDER BY id')]
        measurements = {}
        for implicit in (True, False):
            if implicit:
                with conn.atomic():
                    for sql in upgrade.predecessor(()):
                        conn.execute(sql.replace(' OR OLD.sources IS NOT NEW.sources', ''))
            try:
                with monkeypatch.context() as trial:
                    if implicit:
                        trial.setattr(recommendation_invalidation, 'queue_refresh', lambda _conn: None)
                    elapsed = {}

                    def measure(name, operation, *, signals=True):
                        revision = worker_settings.number(conn, REFRESH_REVISION)
                        changes = conn.total_changes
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
                        assert (delta > 0) if signals else delta == 0
                        elapsed[name] = dict(seconds=duration, writes=conn.total_changes - changes,
                                             vm_steps_rounded_down=steps, refresh_requests=delta)
                        return result

                    measure('history_events_500', lambda: store.history.import_listening_events(account,
                        [(key, None, 1765300000) for key, _recording, _entry in subjects],
                        source='takeout', source_timezone='UTC'))
                    measure('history_days_500', lambda: store.history.repository.record_days(account, 1.,
                        [(key, key, recording, '2026-12-10', '2026-12-10', 'independent')
                         for key, recording, _entry in subjects], 'UTC'))
                    playlist = measure('playlist_500', lambda: store.playlists.repository.create_device_playlist(
                        '2249 refresh rehearsal', [(entry, None, None) for _key, _recording, entry in subjects],
                        account_id=account))
                    measure('playlist_replace_250', lambda: store.playlists.repository.replace_device_playlist(
                        playlist, [(None, entry, None, None) for _key, _recording, entry in subjects[250:]]))
                    generated = store.playlists.repository.create_device_playlist(
                        '2249 generated rehearsal', [], account_id=account, generated=True, allow_empty=True)
                    measure('generated_playlist_500', lambda: store.playlists.repository.set_playlist_tracks(
                        generated, [entry for _key, _recording, entry in subjects]), signals=False)

                    def replace_albums(ids):
                        repository = store.collection.repository
                        with repository.membership_transaction():
                            previous_subjects = repository.delete_album_memberships(account)
                            for album in ids:
                                repository.save_album_membership(album, account)
                            repository.refresh_library(ids, previous_subjects)

                    measure('saved_albums_100', lambda: replace_albums(albums))
                    measure('saved_albums_remove', lambda: replace_albums([]))

                    def partial_tracklist():
                        with conn.atomic():
                            return album_tracklists.cache(conn, partial_album, '2249-partial-rehearsal', [],
                                entries=[{'entry_id': entry} for _key, _recording, entry in subjects], complete=False)

                    tracklist = measure('partial_tracklist_500', partial_tracklist)
                    with conn.atomic():
                        store.collection.repository.delete_tracklists([tracklist])
                    measure('playlist_remove', lambda: store.playlists.repository.remove_playlist(playlist))
                    store.playlists.repository.remove_playlist(generated)
                    measure('history_events_remove', lambda: store.history.remove_listening_source('takeout', account))
                    measure('history_days_remove', lambda: store.history.repository.reset_play_history(account))
                    measurements['triggers' if implicit else 'repositories'] = elapsed
            finally:
                if implicit:
                    with conn.atomic():
                        upgrade.install(conn, None)
            assert [tuple(row) for row in conn.execute(
                'SELECT id,has_saved_source,has_eligible_listen,in_collection_album FROM recordings ORDER BY id')] == initial_flags
        before_revision = worker_settings.number(conn, REFRESH_REVISION)
        with pytest.raises(RuntimeError, match='rollback'), conn.atomic():
            store.history.import_listening_events(account, [(subjects[0][0], None, 1765300000)], source='takeout')
            assert worker_settings.number(conn, REFRESH_REVISION) > before_revision
            raise RuntimeError('rollback')
        assert worker_settings.number(conn, REFRESH_REVISION) == before_revision
        assert not conn.execute('SELECT 1 FROM play_events WHERE account_id=?', (account,)).fetchone()
        migrate(conn)
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        report.update(installed_schema=installed, predecessor_schema=308, schema=309,
                      triggers_before=len(triggers), triggers_after=len(remaining),
                      existing_rows_preserved=True, queue_preserved=True, history_preserved=True,
                      rollback='passed', measurements=measurements,
                      comparison='committed writers; old triggers restored only for comparison; evidence removed between trials')
        report_file('/tmp/recommendation-repository-updates-actual.json').write_text(json.dumps(report, indent=2))
        print(json.dumps(report, indent=2))
