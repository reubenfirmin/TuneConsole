"""Core DB, reader-pool, cursor-iteration, local-metadata and shell-render overhead checks (#2232)."""
import os
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient

from yt_playlist.composition import updatecheck
from yt_playlist.core.db_context import RequestRead
from yt_playlist.core.db_diagnostics import DiagnosticCursor
from yt_playlist.composition.store import Store
from yt_playlist.composition import store_composition
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.repos import metadata_writes
from yt_playlist.web.app import create_app


def test_sqlite_pragmas_and_pooled_reader_reuse_without_rebind(tmp_path, monkeypatch):
    path = tmp_path / 'perf.db'
    store = Store(path)
    try:
        store.init_schema()
        assert store.conn.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'wal'
        assert store.conn.execute('PRAGMA synchronous').fetchone()[0] == 1  # NORMAL
        assert store.conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert store.conn.execute('PRAGMA temp_store').fetchone()[0] == 2  # MEMORY
        assert store.conn.execute('PRAGMA cache_size').fetchone()[0] == -16384
        assert store.conn.execute('PRAGMA mmap_size').fetchone()[0] == 268435456

        store._close_reader_pool(permanent=False)
        makes, binds, db_lists = [], [], []
        original_make = store._make_reader
        original_bind = store_composition.bind
        original_exec = DiagnosticCursor.execute

        def observed_make(**kwargs):
            makes.append(kwargs)
            return original_make(**kwargs)

        def observed_bind(target):
            binds.append(target)
            return original_bind(target)

        def observed_exec(cursor, sql, parameters=()):
            if 'database_list' in sql.lower():
                db_lists.append(sql)
            return original_exec(cursor, sql, parameters)

        monkeypatch.setattr(store, '_make_reader', observed_make)
        monkeypatch.setattr(store._application, 'bind', observed_bind)
        monkeypatch.setattr(DiagnosticCursor, 'execute', observed_exec)

        seen_conns = []
        for _ in range(5):
            with RequestRead(store).entered():
                conn = store.conn
                seen_conns.append(conn)
                assert conn.execute('PRAGMA query_only').fetchone()[0] == 1
                assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 0
                assert conn.execute('PRAGMA temp_store').fetchone()[0] == 2
                assert conn.execute('PRAGMA cache_size').fetchone()[0] == -16384
                assert conn.execute('PRAGMA mmap_size').fetchone()[0] == 268435456
                assert store.settings.get_setting('missing') is None

        assert len(makes) == 1
        assert len(binds) == 1
        assert db_lists == []
        assert len(set(seen_conns)) == 1
        assert not seen_conns[0].in_transaction
    finally:
        store.conn.close()
    assert seen_conns
    try:
        seen_conns[0].execute('SELECT 1')
        raise AssertionError('Pooled reader remained open after store.conn.close()')
    except sqlite3.ProgrammingError as exc:
        assert 'closed' in str(exc)


def test_album_tracks_table_returns_constant_without_opening_reader(file_backed_store, monkeypatch):
    store = file_backed_store
    store._close_reader_pool(permanent=False)

    def fail_reader(**kwargs):
        raise AssertionError('album_tracks_table unexpectedly opened a reader')

    monkeypatch.setattr(store, '_make_reader', fail_reader)
    assert store.tracks.repository.album_tracks_table == 'album_tracks'


def test_local_display_metadata_caches_across_readers_batches_choices_and_skips_complete_rows(
        file_backed_store, tmp_path, monkeypatch):
    from yt_playlist.library import local_music

    store = file_backed_store
    files = {}
    for index in range(15):
        local_id = f'local-{index}'
        audio = tmp_path / f'{local_id}.mp3'
        audio.write_bytes(local_id.encode())
        files[local_id] = {
            'root': str(tmp_path), 'file': audio.name,
            'revision': local_music.file_revision(audio.stat()),
            'title': f'Song {index}', 'artist': f'Artist {index}',
            'album': f'Album {index}', 'year': '2020', 'duration': 180, 'tagged': True,
        }
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}}, 'files': files}, 100.)
    entry_0 = store.conn.execute("SELECT id FROM track_sources WHERE local_id='local-0'").fetchone()[0]
    store.metadata_choices.choose(entry_0, 'album', 'Chosen Album', now=101.)
    store.metadata_choices.choose(entry_0, 'title', 'Chosen Title', now=101.)

    has_choice_calls = []
    monkeypatch.setattr(metadata_writes, 'has_choice',
                        lambda *args, **kwargs: has_choice_calls.append(args))
    exec_count = []
    original_exec = DiagnosticCursor.execute

    def counted_exec(cursor, sql, parameters=()):
        exec_count.append(sql)
        return original_exec(cursor, sql, parameters)

    monkeypatch.setattr(DiagnosticCursor, 'execute', counted_exec)
    first = store.tracks.local_display_metadata()
    first_queries = len(exec_count)
    assert has_choice_calls == []
    assert first['local-0']['album'] == 'Chosen Album'
    assert first['local-0']['title'] == 'Chosen Title'
    assert 'album' not in first['local-1']
    assert 'title' not in first['local-1']
    # At most 6 queries on a cold miss regardless of how many @local-recording: tracks exist.
    assert first_queries <= 6, first_queries

    exec_count.clear()
    second = store.tracks.local_display_metadata()
    assert second is first
    # Cache hit executes only PRAGMA data_version (1 query), zero table scans.
    assert len(exec_count) <= 1, exec_count

    with RequestRead(store).entered():
        exec_count.clear()
        third = store.tracks.local_display_metadata()
        assert third is first
        assert len(exec_count) <= 1, exec_count

    # Complete YouTube rows skip local_display_metadata altogether.
    called = []
    monkeypatch.setattr(store.tracks.local_sources, 'local_display_metadata_by_recording',
                        lambda: called.append(True) or {})
    rows = [{'recording_id': 999, 'album': 'Album', 'year': '2024', 'thumbnail': 'https://img.example/a.jpg'}]
    assert store.tracks.recording_presentation(rows) == rows
    assert called == []

    # Writing a new choice invalidates the cache immediately on the next read.
    entry1 = store.conn.execute("SELECT id FROM track_sources WHERE local_id='local-1'").fetchone()[0]
    store.metadata_choices.choose(entry1, 'album', 'New Album', now=102.)
    refreshed = store.tracks.local_display_metadata()
    assert refreshed is not first
    assert refreshed['local-1']['album'] == 'New Album'


def test_local_music_available_source_evaluates_catalog_once(file_backed_store, monkeypatch):
    store = file_backed_store
    local_music = LocalMusic(store, work=None, stopping=lambda: False, now=lambda: 100.)
    calls = []
    original = store.tracks.local_display_metadata

    def counted():
        calls.append(True)
        return original()

    monkeypatch.setattr(store.tracks, 'local_display_metadata', counted)
    assert local_music.available_source('missing', 'rec:missing') is None
    assert len(calls) == 1


def test_diagnostic_cursor_batches_iteration_calls(store, monkeypatch):
    calls = []
    original_call = DiagnosticCursor._call

    def counted_call(cursor, stage, target, *args):
        if stage == 'iterate':
            calls.append(stage)
        return original_call(cursor, stage, target, *args)

    monkeypatch.setattr(DiagnosticCursor, '_call', counted_call)
    rows = [row[0] for row in store.conn.execute(
        'WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<500) SELECT x FROM n')]
    assert len(rows) == 500 and rows[0] == 1 and rows[-1] == 500
    assert len(calls) <= 12, len(calls)


def test_asset_version_freezes_in_packaged_install_and_shell_checks_cache_by_epoch(
        file_backed_store, monkeypatch):
    store = file_backed_store
    store.settings.set_setting('early_adopter_notice', 'Welcome notice')
    store.settings.set_setting('onboard_player_tour_dismissed', '0')
    monkeypatch.setattr(updatecheck, '_is_editable_install', lambda: False)
    app = create_app(store, lambda: {}, now_fn=lambda: 1000., background_work=False)

    scandirs = []
    original_scandir = os.scandir

    def counted_scandir(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path).name == 'static':
            scandirs.append(path)
        return original_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, 'scandir', counted_scandir)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        first = client.get('/setup')
        assert first.status_code == 200
        assert 'Welcome notice' in first.text
        assert len(scandirs) == 1

        # Subsequent renders perform zero static scans and zero shell settings queries.
        shell_queries = []
        original_exec = DiagnosticCursor.execute

        def counted_shell(cursor, sql, parameters=()):
            params = parameters.values() if isinstance(parameters, dict) else parameters
            if sql.lstrip().upper().startswith('SELECT') and (
                'early_adopter_notice' in sql or 'onboard_player_tour_dismissed' in sql
                or any(p in ('early_adopter_notice', 'onboard_player_tour_dismissed') for p in params)
            ):
                shell_queries.append((sql, tuple(params)))
            return original_exec(cursor, sql, parameters)

        monkeypatch.setattr(DiagnosticCursor, 'execute', counted_shell)
        second = client.get('/setup')
        assert second.status_code == 200
        assert 'Welcome notice' in second.text
        assert len(scandirs) == 1
        assert shell_queries == []

        # Updating the setting bumps the DB epoch and invalidates the shell cache immediately.
        store.settings.set_setting('early_adopter_notice', '')
        third = client.get('/setup')
        assert third.status_code == 200
        assert 'Welcome notice' not in third.text
        assert len(shell_queries) == 1


def test_pinned_request_read_preserves_shell_cache_and_rejects_concurrent_write_epoch(
        file_backed_store, monkeypatch):
    store = file_backed_store
    store.settings.set_setting('early_adopter_notice', 'Pinned notice')
    store.settings.set_setting('onboard_player_tour_dismissed', '0')
    app = create_app(store, lambda: {}, now_fn=lambda: 1000., background_work=False)

    with TestClient(app, base_url='http://127.0.0.1') as client:
        first = client.get('/')
        assert first.status_code == 200
        assert 'Pinned notice' in first.text

        shell_queries = []
        original_exec = DiagnosticCursor.execute

        def counted_shell(cursor, sql, parameters=()):
            params = parameters.values() if isinstance(parameters, dict) else parameters
            if sql.lstrip().upper().startswith('SELECT') and (
                'early_adopter_notice' in sql or 'onboard_player_tour_dismissed' in sql
                or any(p in ('early_adopter_notice', 'onboard_player_tour_dismissed') for p in params)
            ):
                shell_queries.append((sql, tuple(params)))
            return original_exec(cursor, sql, parameters)

        monkeypatch.setattr(DiagnosticCursor, 'execute', counted_shell)
        second = client.get('/')
        assert second.status_code == 200
        assert 'Pinned notice' in second.text
        assert shell_queries == []

        store.settings.set_setting('early_adopter_notice', '')
        third = client.get('/')
        assert third.status_code == 200
        assert 'Pinned notice' not in third.text
        assert len(shell_queries) == 1

    # Leaving read_view(pinned=True) inside RequestRead must close its read transaction,
    # and a concurrent writer commit while pinned must invalidate db_epoch() for that view.
    import threading
    with RequestRead(store).entered() as scope:
        with store.read_view(pinned=True) as view:
            assert view.conn.in_transaction
            epoch_before = store.db_epoch(view.conn)
            assert epoch_before is not None
            writer = threading.Thread(
                target=store.settings.set_setting, args=('early_adopter_notice', 'Concurrent write'))
            writer.start()
            writer.join(timeout=5)
            assert not writer.is_alive()
            assert store.db_epoch(view.conn) is None
        assert not scope.view().conn.in_transaction
        assert store.db_epoch(scope.view().conn) is not None
