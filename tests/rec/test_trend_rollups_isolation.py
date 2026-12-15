"""Maintenance must not monopolize the database used by interactive requests."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
from yt_playlist.core import sqlite as sqlite3
import threading
from types import SimpleNamespace

import pytest

from tests.conftest import seed_catalog_track
from yt_playlist.core.activity import Activity
from yt_playlist.core.db_snapshot import ReadSnapshot
from yt_playlist.rec import trend_rollups
from yt_playlist.controllers import trend_preparation
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.repos.trends import TrendsRepo


@pytest.fixture(params=["memory", "file"])
def database(request, tmp_path, consumer_store):
    store = consumer_store(":memory:" if request.param == "memory" else tmp_path / "state.db")
    store.accounts.upsert_account("me", None, True)
    seed_catalog_track(store, "song", "Song", "Artist", video_id="video")
    store.history.record_history_plays(1, 5 * 86400, ["song"], source_timezone="UTC")
    yield store
    store.conn.close()


def test_slow_rollup_sql_allows_ui_reads_and_writes_before_shutdown(tmp_path, monkeypatch, consumer_store):
    store = consumer_store(tmp_path / "state.db")
    store.accounts.upsert_account('Listener',None,True)
    store.history.record_history_plays(1,86400,['saved'],source_timezone='UTC')
    store.rec_proposals.put_proposals("trend_rollups", {"saved": True})
    entered = threading.Event()
    reader_connections = []
    work = Activity()
    worker = RecWorker(SimpleNamespace(store=store, work=work,
        logger=logging.getLogger(__name__), now_fn=lambda: 86400))

    first_play_map = TrendsRepo.first_play_map

    def slow_query(repo, kind):
        if kind != 'artist':
            return first_play_map(repo, kind)
        reader_connections.append(repo.conn)
        repo.conn.create_function("query_started", 0, lambda: (entered.set(), 0)[1])
        repo.conn.execute("WITH RECURSIVE slow(n) AS (VALUES(query_started()) UNION ALL "
                          "SELECT n+1 FROM slow WHERE n<1000000000) SELECT sum(n) FROM slow").fetchone()

    monkeypatch.setattr(TrendsRepo, "first_play_map", slow_query)
    monkeypatch.setattr(worker, "_rebuild", lambda: worker.projections.run("trends"))

    async def ui_interaction():
        # Deliberately execute these synchronous repository calls on an event loop, as some
        # existing async handlers do. A blocked shared lock would freeze that loop too.
        assert store.trends.first_play_map("track") == {"saved": 1}
        assert store.rec_proposals.get_proposals("trend_rollups") == {"saved": True}
        store.settings.set_setting("interactive-write", "saved")
        await asyncio.sleep(0)
        return store.settings.get_setting("interactive-write")

    with ThreadPoolExecutor(1) as ui:
        try:
            worker._schedule(full=True)
            assert entered.wait(5)
            assert reader_connections[0] is not store.conn
            assert ui.submit(asyncio.run, ui_interaction()).result(2) == "saved"
            assert worker.busy  # the slow query is still running, not just finished quickly
            work.close_admission()
            worker.shutdown()
            assert worker.work.wait(3)
            worker.finish_shutdown()
            assert work.wait(0)
            assert store.trends.first_play_map("track") == {"saved": 1}
            assert store.rec_proposals.get_proposals("trend_rollups") == {"saved": True}
            assert not store.conn.in_transaction
        finally:
            work.close_admission()
            worker.shutdown()
            assert worker.work.wait(5)
            worker.finish_shutdown()
            store.conn.close()


def test_source_reset_during_calculation_cannot_publish_stale_rollup(database, monkeypatch):
    store = database
    store.rec_proposals.put_proposals("trend_rollups", {"saved": True})
    calculate = trend_preparation.calculate

    def reset_during_calculation(reader, now):
        payload = calculate(reader, now)
        store.history.reset_play_history(1)
        return payload

    monkeypatch.setattr(trend_preparation, "calculate", reset_during_calculation)
    assert trend_rollups.build(store, 6 * 86400) is None
    assert not store.trends.first_play_map("track")
    assert store.rec_proposals.get_proposals("trend_rollups") == {"saved": True}
    assert not store.conn.in_transaction
    monkeypatch.setattr(trend_preparation, "calculate", calculate)
    assert trend_rollups.build(store, 6 * 86400)["story"] is None


def test_failed_publication_keeps_previous_index_rollup_and_review_stamp(database):
    store = database
    store.rec_proposals.put_proposals("trend_rollups", {"saved": True})
    store.settings.set_setting("trend_spotlight_review_month", "saved")
    with store.conn:
        store.conn.execute("CREATE TEMP TRIGGER reject_rollup BEFORE UPDATE OF display_key ON collection_file_writes "
                           "WHEN NEW.display_key='prepared_home:trend_rollups' "
                           "BEGIN SELECT RAISE(ABORT,'rejected publication'); END")
    with pytest.raises(sqlite3.IntegrityError, match="rejected publication"):
        trend_rollups.build(store, 6 * 86400)
    assert store.trends.first_play_map("track") == {"song": 5}
    assert store.rec_proposals.get_proposals("trend_rollups") == {"saved": True}
    assert store.settings.get_setting("trend_spotlight_review_month") == "saved"
    assert not store.conn.in_transaction


@pytest.mark.parametrize('reset_after', ['reader_release', 'publication'])
def test_reset_cannot_interleave_final_recap_publication(database, monkeypatch, reset_after):
    store = database
    store.rec_proposals.put_proposals('trend_rollups', {'saved': True})
    release = ReadSnapshot.release_reader
    reset, blocked = [], []

    def release_then_reset(snapshot):
        release(snapshot)
        if reset_after == 'reader_release' and snapshot.source is store and not reset:
            store.history.reset_play_history(1)
            reset.append(True)

    monkeypatch.setattr(ReadSnapshot, 'release_reader', release_then_reset)
    trends = store.trends
    publish = trends.publish_rollup

    def publish_then_try_reset(*args, **kwargs):
        assert not store.conn.in_transaction
        publish(*args, **kwargs)
        assert not store.conn.in_transaction
        if reset_after == 'publication':
            def competing_reset():
                if not store._lock.acquire(blocking=False):
                    blocked.append(True)
                    return
                try:
                    store.history.reset_play_history(1)
                    reset.append(True)
                finally:
                    store._lock.release()
            contender = threading.Thread(target=competing_reset)
            contender.start()
            contender.join(5)
            assert not contender.is_alive()

    monkeypatch.setattr(trends, 'publish_rollup', publish_then_try_reset)
    result = trend_rollups.build(store, 35 * 86400)
    if reset_after == 'reader_release':
        assert reset and result is None
        assert not store.trends.first_play_map('track')
        assert store.rec_proposals.get_proposals('trend_rollups') == {'saved': True}
    else:
        assert blocked and not reset
        assert result is not None
        assert store.rec_proposals.get_proposals('trend_rollups') == result
    assert not store.conn.in_transaction


def test_reader_cannot_modify_source_and_retains_its_input_snapshot(database):
    store = database
    store.settings.set_setting("input", "old")
    with store.read_snapshot() as snapshot:
        reader = snapshot.store
        with pytest.raises(sqlite3.DatabaseError):
            reader.settings.set_setting("input", "unauthorized")
        store.settings.set_setting("input", "new")
        assert reader.settings.get_setting("input") == "old"
        assert snapshot.publish(lambda: pytest.fail("stale snapshot published"), validate_inputs=True) is False
    assert store.settings.get_setting("input") == "new"


def test_other_connection_commit_is_detected_even_without_primary_connection_changes(tmp_path, consumer_store):
    path = tmp_path / "state.db"
    store = consumer_store(path)
    try:
        with store.read_snapshot() as snapshot:
            with sqlite3.connect(path) as writer:
                writer.execute("INSERT INTO settings(key,value) VALUES ('external','changed')")
            assert snapshot.publish(lambda: pytest.fail("stale external snapshot published"), validate_inputs=True) is False
        assert store.settings.get_setting("external") == "changed"
    finally:
        store.conn.close()
