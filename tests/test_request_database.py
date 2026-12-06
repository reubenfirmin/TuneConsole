"""Foreground requests use committed readers independently of the worker writer."""
import sqlite3
import threading

from fastapi import APIRouter, FastAPI, Form
from fastapi.testclient import TestClient

from yt_playlist.core.activity import Activity
from yt_playlist.web.database_reads import DatabaseReadMiddleware
from yt_playlist.web.commands import include_commands, journal_endpoint


def test_captured_repository_reads_while_worker_holds_writer(file_backed_store):
    store = file_backed_store
    store.conn.execute('PRAGMA journal_mode=WAL')
    store.settings.set_setting('test_reader', 'committed')
    settings = store.settings
    work = Activity()
    work.coordinator.writer = store
    entered, release = threading.Event(), threading.Event()
    app = FastAPI()
    app.add_middleware(DatabaseReadMiddleware, store=store)

    @app.get('/read')
    def read():
        return {'value': settings.get_setting('test_reader'),
                'query_only': store.conn.execute('PRAGMA query_only').fetchone()[0]}

    def background():
        with store._lock:
            store.conn.execute("UPDATE settings SET value='pending' WHERE key='test_reader'")
            entered.set()
            try:
                assert release.wait(5)
            finally:
                store.conn.rollback()

    # This fixture deliberately holds a writer; ordinary workers are query-only.
    running = work.submit(background)
    assert entered.wait(5)
    try:
        with TestClient(app) as client:
            assert client.get('/read').json() == {'value': 'committed', 'query_only': 1}
            assert not running.done()
    finally:
        release.set()
        running.result(5)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_read_request_cannot_write_but_explicit_command_can(file_backed_store):
    store = file_backed_store
    work = Activity()
    work.coordinator.writer = store
    app = FastAPI()
    app.add_middleware(DatabaseReadMiddleware, store=store)

    @app.get('/read')
    def read():
        try:
            store.settings.set_setting('test_reader', 'unexpected')
        except sqlite3.OperationalError as exc:
            assert 'readonly' in str(exc)
            return {'rejected': True}
        raise AssertionError('Reader allowed a mutation')

    @app.post('/command')
    async def command():
        await work.to_thread(store.settings.set_setting, 'test_reader', 'confirmed')
        return {'value': store.settings.get_setting('test_reader')}

    try:
        with TestClient(app) as client:
            assert client.get('/read').json() == {'rejected': True}
            assert client.post('/command').json() == {'value': 'confirmed'}
    finally:
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_sync_commands_and_nested_routers_use_coordinator(file_backed_store):
    store = file_backed_store
    work = Activity()
    work.coordinator.writer = store
    app = FastAPI()
    app.add_middleware(DatabaseReadMiddleware, store=store)
    child, parent = APIRouter(), APIRouter()

    @child.post('/write/{value}')
    def write(value: str, target: str = Form(...), name: str = Form(...)):
        assert work.coordinator.current and work.coordinator.writing
        saved = f'{value}:{target}:{name}'
        store.settings.set_setting('test_command', saved)
        return {'saved': saved}

    @child.post('/capture')
    @journal_endpoint
    def capture():
        assert not work.coordinator.current
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        return {'accepted': True}

    parent.include_router(child)
    include_commands(app, parent, work)
    try:
        with TestClient(app) as client:
            response = client.post('/write/confirmed', data={'target': 'playlist', 'name': 'Evening mix'})
            assert response.status_code == 200
            assert response.json() == {'saved': 'confirmed:playlist:Evening mix'}
            assert client.post('/capture').json() == {'accepted': True}
        assert store.settings.get_setting('test_command') == 'confirmed:playlist:Evening mix'
    finally:
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_app_navigation_and_journal_capture_do_not_join_a_busy_writer(file_backed_store, monkeypatch):
    """Exercise the app's real routes, shared template lookups and journal port.

    The held transaction is a deadlock detector, not a simulated slow query or
    a page timing target. Every response must arrive while that turn still owns
    the writer. No fallback connection or suspended worker is needed to read.
    """
    from yt_playlist.rec import choice_evidence
    from yt_playlist.web.app import create_app

    store = file_backed_store
    store.accounts.upsert_account('main', None, True)
    store.settings.set_setting('test_navigation', 'committed')
    app = create_app(store, dict, now_fn=lambda: 1000., background_work=False)
    ctx = app.state.ctx
    # Observe capture without letting its consumer join the held writer yet.
    store.choice_capture.wake = lambda: None
    scheduled = []
    monkeypatch.setattr(ctx.rec_worker, '_schedule', lambda **kw: scheduled.append(kw))
    entered, release = threading.Event(), threading.Event()

    @app.get('/test/offered-choice')
    def offered():
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        return {'offer': choice_evidence.present(store, 'albums',
            [{'id': 'album', 'browse_id': 'album', 'artist': 'Artist', 'title': 'Album'}],
            1000., context={}, window='navigation')}

    def background():
        with store._lock:
            store.conn.execute("UPDATE settings SET value='pending' WHERE key='test_navigation'")
            entered.set()
            try:
                assert release.wait(20)
            finally:
                store.conn.rollback()

    # Retain the held-write invariant through the coordinator's command entry.
    running = ctx.work.submit(background)
    assert entered.wait(5)
    acquire_writer = store._connection_lock.acquire

    def owned_writer(*args, **kwargs):
        assert ctx.work.coordinator.current, 'Navigation attempted to acquire the application writer'
        return acquire_writer(*args, **kwargs)

    monkeypatch.setattr(store._connection_lock, 'acquire', owned_writer)
    client = TestClient(app)
    try:
        for path in ('/artists', '/charts', '/taste', '/enrich', '/setup') * 2:
            assert client.get(path).status_code == 200, path
            assert not running.done(), path
        offer = client.get('/test/offered-choice').json()['offer']
        assert offer and store.choice_capture.get(offer)['options'][0]['id'] == 'album'
        assert not running.done()
        assert scheduled == []
    finally:
        release.set()
        running.result(5)
        client.close()
        ctx.work.coordinator.shutdown()
        assert ctx.work.coordinator.join(5)
        ctx.rec_worker.preparation.close()
