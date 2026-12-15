"""Reporting detaches its inputs; prepared output commits across named owners."""
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.rec import scorecard
from tests.store_fixture_support import bounded_consumer_schema, initialize_consumer, native_sql_calls


pytestmark = pytest.mark.usefixtures('native_sql_calls')


@pytest.fixture(scope='module')
def publication_schema():
    with bounded_consumer_schema(()) as schema:
        yield schema


def test_scorecard_inputs_remain_usable_after_all_connections_close(tmp_path, publication_schema):
    store = Store(tmp_path / "report.db")
    store.conn.execute('PRAGMA synchronous=OFF')
    initialize_consumer(store, publication_schema)
    try:
        iid = store.accounts.upsert_account("main", None, True)
        store.tracks.upsert_track("video", "Song", "Artist", None, 200)
        store.rec_ledger.record_served_impressions("shown", "home", [{
            "key": "song|artist", "rank": 1,
            "provenance": {"candidate": {"video_id": "video"}},
        }], 100)
        store.history.record_play_event(iid, "song|artist", "video", 120)
        inputs = store.rec_ledger.scorecard_inputs(90, 110)
        expected = scorecard.recommendation_scorecard(store, 90, 110)
    finally:
        store.conn.close()
    assert scorecard.summarize(inputs, 90, 110) == expected
    assert expected["played"] == 1
