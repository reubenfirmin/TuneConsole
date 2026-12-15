"""Focused regression checks for #2256 worker_refactor defects."""
from yt_playlist.core import sqlite as sqlite3
from types import SimpleNamespace

import pytest

from yt_playlist.controllers.sync_commands import SyncCommands
from yt_playlist.core.activity import Activity, WorkClosing
from yt_playlist.composition.store import Store
from yt_playlist.repos import recording_library
from yt_playlist.web.jobs import SyncJobs


def test_diagnostic_cursor_preserves_iter_identity_and_prefetched_rows(store):
    cur = store.conn.execute(
        "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM cnt WHERE x < 10) SELECT x FROM cnt"
    )
    assert iter(cur) is cur
    assert next(cur)[0] == 1
    assert cur.fetchone()[0] == 2
    assert [row[0] for row in cur.fetchmany(3)] == [3, 4, 5]
    seen = []
    for row in cur:
        seen.append(row[0])
        if len(seen) == 2:
            break
    assert seen == [6, 7]
    assert [row[0] for row in cur.fetchall()] == [8, 9, 10]
    assert cur.fetchone() is None
    assert cur.fetchall() == []


def test_pooled_reader_detects_external_write_without_prior_db_epoch(file_backed_store):
    store = file_backed_store
    # Checkout and return a pooled reader WITHOUT calling db_epoch().
    with store.read_view() as reader:
        first_conn = reader.conn
        reader.conn.execute('SELECT 1').fetchone()
    before_epoch = store.db_epoch()

    # Perform an external write via a separate SQLite connection.
    ext = sqlite3.connect(str(store._db_path))
    try:
        ext.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('external_probe', '1')")
        ext.commit()
    finally:
        ext.close()

    # Reusing the pooled reader must advance db_epoch().
    with store.read_view() as reader:
        assert reader.conn is first_conn
        after_epoch = store.db_epoch(reader.conn)
    assert after_epoch[0] > before_epoch[0]


def test_sync_commands_start_raises_work_closing_when_continuation_rejected():
    work = Activity()
    jobs = SyncJobs()
    commands = SyncCommands(jobs, work, lambda: None, due=lambda *a, **k: False, state=lambda: {}, enabled=lambda: True)

    def reject(*args, **kwargs):
        raise RuntimeError('Coordinator stopped')

    work.coordinator.submit = reject
    with pytest.raises(WorkClosing):
        commands.start()
    assert jobs.find_active_library() is None


def test_app_shell_checks_and_maintenance_notice_outside_request_read(file_backed_store):
    from yt_playlist.web.app import create_app

    store = file_backed_store
    app = create_app(store, dict, background_work=False)
    store.settings.set_setting('early_adopter_notice', 'shown')
    notice_fn = app.state.ctx.templates.env.globals['early_adopter_notice']
    status_fn = app.state.ctx.templates.env.globals['storage_maintenance_status']

    assert notice_fn() == 'shown'
    status = status_fn()
    assert isinstance(status, dict)
    store.settings.set_setting('early_adopter_notice', '')
    assert notice_fn() == ''


def test_recording_library_public_helper_excludes_non_library_recordings(store):
    sql = recording_library.library_tracks_sql(include_playable=False)
    assert recording_library.IN_LIBRARY_SQL in sql
    store.tracks.upsert_track('lib-vid', 'Lib Song', 'Artist A', '', 180, 1)
    store.tracks.upsert_track('disc-vid', 'Disc Song', 'Artist B', '', 200, 1, library=False)
    rows = store.conn.execute(sql).fetchall()
    videos = {row['video_id'] for row in rows}
    assert 'lib-vid' in videos
    assert 'disc-vid' not in videos
