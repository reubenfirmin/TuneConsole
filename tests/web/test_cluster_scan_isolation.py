"""Clusters scans keep ASGI/bridge work live and own their private readers."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from yt_playlist.core import sqlite as sqlite3
import threading
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import numpy as np
import pytest

from yt_playlist.core.activity import Activity, WorkClosing
from yt_playlist.core.bridge import Bridge
from yt_playlist.repos.cluster_evidence import ClusterEvidenceRepo
from yt_playlist.repos.embeddings import EmbeddingRepo
from yt_playlist.web.routes import bridge, clusters
from yt_playlist.web.database_reads import DatabaseReadMiddleware


@pytest.fixture(params=['memory', 'file'])
def database(request, tmp_path, consumer_store):
    store = consumer_store(':memory:' if request.param == 'memory' else tmp_path / 'clusters.db')
    store.accounts.upsert_account('Listener', None, True)
    keys = []
    for i in range(3):
        store.tracks.upsert_track(f'v{i}', f'Track {i}', f'Artist {i}', '', 200)
        keys.append(store.tracks.identity_key_for_video(f'v{i}'))
    store.rec_model.replace_rec_vectors([(key, np.asarray([1, i / 10], np.float32).tobytes())
                                         for i, key in enumerate(keys)])
    yield store, keys
    store.conn.close()


def application(store):
    store.settings.set_setting('ui-write', 'responsive')
    ctx = SimpleNamespace(store=store, now_fn=lambda: 1000, work=Activity(), bridge=Bridge(),
                          templates=None, local_music=None)
    ctx.work.coordinator.writer = store
    app = FastAPI()
    app.add_middleware(DatabaseReadMiddleware, store=store)
    app.include_router(clusters.build(ctx))
    app.include_router(bridge.build(ctx))

    @app.get('/responsive')
    async def responsive():
        # Ordinary navigation reads independently while the scan computes.
        return {'thread': threading.get_ident(), 'value': store.settings.get_setting('ui-write')}

    return ctx, app


def slow_vector_loading(store, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    readers, threads = [], []
    original = EmbeddingRepo.rows

    def load(repo, name, keys=None):
        if name != 'rec_vectors':
            return original(repo, name, keys)
        assert store.conn is not store._connection
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        assert repo.conn is not store.conn
        readers.append(repo.conn)
        threads.append(threading.get_ident())
        repo.conn.create_function('scan_started', 0, lambda: (entered.set(), 0)[1])
        repo.conn.create_function('scan_released', 0, lambda: int(release.is_set()))
        # Slow the actual vector-loading SQL boundary, then load/score real saved
        # vectors. Cancellation uses the Store's normal SQLite progress handler.
        repo.conn.execute('WITH RECURSIVE slow(n) AS (VALUES(scan_started()) UNION ALL '
                          'SELECT n+1 FROM slow WHERE n<1000000000 AND scan_released()=0) '
                          'SELECT sum(n) FROM slow').fetchone()
        return original(repo, name, keys)

    monkeypatch.setattr(EmbeddingRepo, 'rows', load)
    return entered, release, readers, threads


def test_page_preloads_once_and_clicks_use_current_vectors(database, monkeypatch):
    store, keys = database
    ctx, app = application(store)
    ctx.templates = SimpleNamespace(TemplateResponse=lambda request, name, data: data['have_model'])
    entered, release = threading.Event(), threading.Event()
    reads = []
    original = EmbeddingRepo.rows

    def observe(repo, name, keys=None):
        if keys is None:
            reads.append(name)
            if name == 'rec_vectors':
                entered.set()
                assert release.wait(5)
        return original(repo, name, keys)

    monkeypatch.setattr(EmbeddingRepo, 'rows', observe)
    body = {'pos_keys': [keys[0]], 'include_new': True, 'k': 1}
    with TestClient(app) as client:
        try:
            assert client.get('/clusters').json() is True
            assert entered.wait(2)
            assert client.get('/clusters/search?q=Track').json()
            release.set()
            assert ctx.work.wait(3)
            assert reads == ['rec_vectors', 'rec_content_vectors', 'rec_discovered_content_vectors']
            reads.clear()
            store.settings.set_setting('ui-write', 'updated')
            assert client.post('/clusters/expand', json=body).json()['ring'][0]['key'] == keys[1]
            assert client.post('/clusters/expand', json=body).json()['ring'][0]['key'] == keys[1]
            explanation = client.post('/clusters/explain', json={'key': keys[1], 'path_keys': [keys[0]]})
            assert explanation.json()['score'] is not None
            assert reads == []

            store.rec_model.replace_rec_vectors([
                (key, np.asarray(vector, np.float32).tobytes())
                for key, vector in zip(keys, ([1, 0], [0, 1], [1, 0]))])
            assert client.post('/clusters/expand', json=body).json()['ring'][0]['key'] == keys[2]
            assert reads.count('rec_vectors') == 1
        finally:
            release.set()
            ctx.work.coordinator.shutdown()
            assert ctx.work.coordinator.join(3)


def test_cluster_actions_finish_while_maintenance_is_busy(database):
    store, keys = database
    ctx, app = application(store)
    entered, release = threading.Event(), threading.Event()

    def maintenance():
        entered.set()
        release.wait(10)

    with ThreadPoolExecutor(1) as callers, TestClient(app) as client:
        held = ctx.work.start_worker(maintenance)
        try:
            assert entered.wait(2)
            search = callers.submit(client.get, '/clusters/search?q=Track').result(2)
            assert search.status_code == 200 and search.json()
            expanded = callers.submit(client.post, '/clusters/expand', json={'pos_keys': [keys[0]]}).result(2)
            assert expanded.status_code == 200 and expanded.json()['ring']
            explained = callers.submit(client.post, '/clusters/explain',
                                       json={'key': keys[1], 'path_keys': [keys[0]]}).result(2)
            assert explained.status_code == 200 and explained.json()['key'] == keys[1]
            assert not held.done()
        finally:
            release.set()
            held.result(2)
            ctx.work.coordinator.shutdown()
            assert ctx.work.coordinator.join(3)


@pytest.mark.parametrize('surface', ['expand', 'explain'])
def test_slow_scan_keeps_http_and_bridge_live_and_serializes_other_scans(database, monkeypatch, surface):
    store, keys = database
    ctx, app = application(store)
    entered, release, readers, threads = slow_vector_loading(store, monkeypatch)
    explanations = []
    connection = ClusterEvidenceRepo.connection

    def observe(repo, *args, **kwargs):
        explanations.append(repo.conn)
        return connection(repo, *args, **kwargs)

    monkeypatch.setattr(ClusterEvidenceRepo, 'connection', observe)
    body = {'pos_keys': [keys[0]], 'key': keys[1], 'path_keys': [keys[0]]}
    with ThreadPoolExecutor(5) as callers, TestClient(app) as client:
        with client.websocket_connect('/bridge/ws', headers={'origin': bridge.EXTENSION_ORIGIN}) as ws:
            first = callers.submit(client.post, '/clusters/' + surface, json=body)
            try:
                assert entered.wait(2)
                ping = callers.submit(client.get, '/responsive').result(2).json()
                assert ping['thread'] != threads[0] and ping['value'] == 'responsive'
                remote = callers.submit(ctx.bridge.execute, 'GET', 'test', None, timeout=2)
                frame = callers.submit(ws.receive_json).result(2)
                ws.send_json({'id': frame['id'], 'status': 200, 'body': 'reply'})
                assert remote.result(2) == (200, 'reply')
                second = callers.submit(client.post, '/clusters/explain', json=body)
                # A same-loop ping runs after the second request has been submitted.
                assert callers.submit(client.get, '/responsive').result(2).status_code == 200
                assert len(readers) == 1
                assert len(explanations) == int(surface == 'explain')
                assert not ctx.work.wait(.01)
            finally:
                release.set()
            assert first.result(3).status_code == 200
            assert second.result(3).status_code == 200
            # The second scan reads fresh connection facts and reuses the matrix.
            assert len(readers) == 1
            assert len(explanations) == 1 + int(surface == 'explain')
            assert explanations[-1] is not readers[0]
            assert ctx.work.wait(2)
            for reader in readers + explanations:
                with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                    reader.execute('SELECT 1')


def test_cancelled_http_scan_interrupts_sql_and_does_not_publish(database, monkeypatch):
    store, keys = database
    ctx, app = application(store)
    entered, release, readers, _ = slow_vector_loading(store, monkeypatch)
    offered = []
    from yt_playlist.rec import measurement
    monkeypatch.setattr(measurement, 'record_recommendations', lambda *a, **kw: offered.append(True))

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            task = asyncio.create_task(client.post('/clusters/expand', json={'pos_keys': [keys[0]]}))
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await asyncio.to_thread(ctx.work.wait, 2)
            assert not offered
            with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                readers[0].execute('SELECT 1')
            release.set()
            # The cancelled worker releases the slot only after it finishes.
            result = await asyncio.wait_for(client.post('/clusters/expand', json={'pos_keys': [keys[0]]}), 3)
            assert result.status_code == 200 and result.json()['ring']

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        assert ctx.work.wait(3)


def test_shutdown_interrupts_active_scan_and_releases_reader(database, monkeypatch):
    store, keys = database
    ctx, app = application(store)
    entered, release, readers, _ = slow_vector_loading(store, monkeypatch)
    with ThreadPoolExecutor(1) as callers, TestClient(app) as client:
        pending = callers.submit(client.post, '/clusters/explain',
                                 json={'key': keys[1], 'path_keys': [keys[0]]})
        try:
            assert entered.wait(2)
            ctx.work.close_admission()
            assert ctx.work.wait(2)
            with pytest.raises(WorkClosing):
                pending.result(2)
            with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                readers[0].execute('SELECT 1')
        finally:
            release.set()
