"""Foreground action lookup and bounded served-recommendation facts."""

import pytest

from tests.store_fixture_support import (
    bounded_consumer_schema, file_consumer_store, reuse_reporting_reader, without_query_timing,
)
from yt_playlist.rec import measurement, scorecard
from yt_playlist.repos.discovery import DiscoveryRepo


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture
def store(file_consumer_store, monkeypatch):
    # Trace consumers read real SQL/files through one unpinned reporting
    # connection. Reader-pool admission has separate owners.
    with reuse_reporting_reader(file_consumer_store, monkeypatch):
        yield file_consumer_store


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    # Measurement storage does not start the HTTP app or periodic workers.
    pass


@pytest.fixture(scope='module')
def _pristine_current_schema():
    # These cases own membership lookup and policy storage, independently of
    # the genre catalog. Keep private SQL, file policies and real snapshots.
    with bounded_consumer_schema(()) as schema:
        yield schema


@pytest.mark.parametrize("membership", ["library", "discovery", "cached", "unknown"])
def test_action_resolution_preserves_membership_without_loading_pool(store, monkeypatch, membership):
    if membership == "library":
        store.tracks.upsert_track("target", "Target", "Artist", None, 100)
    elif membership == "discovery":
        store.discovery.upsert_discovered_track(
            "target|artist", "target", "Target", "Artist", "", None, None, None, "source", 1)
    elif membership == "cached":
        store.tracks.observe_track("target", "Target", "Artist", now=1)
    for i in range(20):
        store.discovery.upsert_discovered_track(
            f"other {i}|artist", f"other-{i}", f"Other {i}", "Artist", "", None, None, None, "source", 1)

    def unexpected(*args, **kwargs):
        pytest.fail("action lookup must not materialize discovery metadata")

    monkeypatch.setattr(store.discovery, "get_discovered_tracks", unexpected)
    monkeypatch.setattr(DiscoveryRepo, "_dtrack_row", unexpected)
    if membership == "library":
        monkeypatch.setattr(store.discovery, "identity_keys_for_video", unexpected)
    for _ in range(2):
        measurement.record_action(store, "start", 100, video_id="target", event_id="action", generated=True)
    rows = store.conn.execute("SELECT identity_key,is_generated FROM rec_response_events").fetchall()
    assert [tuple(row) for row in rows] == ([('target|artist', 1)] if membership in {"library", "discovery"} else [])


def _offer(store, opportunity, now=100, share=.5):
    measurement.record_recommendations(store, "home", [{"key": "song|artist"}], now,
        request_id=opportunity, ranker="ppr", experiment={
            "name": "comparison", "cohort": "stable", "share": share,
            "comparison_id": opportunity, "cluster": opportunity + ":mode"})


def test_discovery_video_lookup_uses_recording_candidate_index(store):
    store.discovery.upsert_discovered_track(
        "target|artist", "target", "Target", "Artist", "", None, None, None, "source", 1)
    statements = []
    with store.read_view() as view:
        view.conn.set_trace_callback(statements.append)
        try:
            assert view.discovery.identity_keys_for_video("target") == ["target|artist"]
        finally:
            view.conn.set_trace_callback(None)
        query = next(sql for sql in statements if 'SELECT r.identity_key' in sql and 'r.discovery_entry_id=e.id' in sql)
        plan = [row[3] for row in view.conn.execute("EXPLAIN QUERY PLAN " + query)]
    assert not any("SCAN r" in row or "SCAN e" in row for row in plan), plan
    assert any("SEARCH r USING" in row and "ix_recording_discovery_candidate" in row for row in plan), plan


def test_experiment_offers_retain_opportunity_linkage_without_policy_storage(store):
    for i in range(30):
        _offer(store, f"opportunity-{i}")
    rows = store.conn.execute("SELECT id FROM rec_served_impressions ORDER BY id").fetchall()
    assert len(rows) == 30
    for i, row in enumerate(rows):
        trace = scorecard.served_recommendation(store, row[0])
        assert trace["provenance"]["experiment"]["cohort"] == "stable"
        assert trace["provenance"]["experiment"]["share"] == .5
        assert trace["provenance"]["experiment"]["comparison_id"] == f"opportunity-{i}"
        assert trace["provenance"]["experiment"]["cluster"] == f"opportunity-{i}:mode"
    _offer(store, "changed-definition", share=.25)
    changed = store.conn.execute("SELECT id FROM rec_served_impressions WHERE request_id='changed-definition'").fetchone()
    assert scorecard.served_recommendation(store, changed[0])["provenance"]["experiment"]["share"] == .25
    assert not store.conn.execute("SELECT 1 FROM sqlite_schema WHERE name='recommendation_policies'").fetchone()


def test_retired_mode_pick_history_stays_readable_without_changing_served_facts(store):
    store.modes.replace_modes([{"mode_id": 7, "label": "Rock", "families": [],
        "centroid": [1., 0.], "size": 1, "rep_keys": []}], [], 1)
    for i in range(100):
        store.modes.log_pick(i + 1, 7, i + 1)
    store.modes.log_impressions(1, [("wheelhouse", 7)], 1)

    _offer(store, "before-picks")
    served_id = store.conn.execute("SELECT id FROM rec_served_impressions").fetchone()[0]
    before = scorecard.served_recommendation(store, served_id)
    assert store.modes.pick_counts() == {7: 100}
    for i in range(100, 200):
        store.modes.log_pick(i + 1, 7, i + 1)
    after = scorecard.served_recommendation(store, served_id)
    assert after['provenance'] == before['provenance']
    assert store.modes.pick_counts() == {7: 200}
    assert store.modes.pick_counts(50, before=100) == {7: 50}


def test_served_facts_remain_traceable_until_impression_retention_expires(store):
    _offer(store, "old", now=1)
    _offer(store, "recent", now=100)
    store.rec_ledger._prune_impression_batch(50)
    impression = store.conn.execute("SELECT id FROM rec_served_impressions").fetchone()[0]
    assert scorecard.served_recommendation(store, impression)["provenance"]["experiment"]["cohort"] == "stable"
    store.rec_ledger._prune_impression_batch(101)
    assert scorecard.served_recommendation(store, impression) is None
