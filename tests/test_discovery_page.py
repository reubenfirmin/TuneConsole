"""Discovery Pools lists track metadata, engagement and expiry without a save action."""

import pytest
from fastapi.testclient import TestClient

from yt_playlist.web.app import create_app
from tests.conftest import FakeClient
from tests.home_fixture_support import without_metadata_providers
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, reuse_reporting_reader,
)


def _client(store, *, background_work=True):
    iid = store.accounts.upsert_account("main", None, True)
    fake = FakeClient()
    return fake, TestClient(create_app(store, lambda: {iid: fake}, now_fn=lambda: 1000.0,
                                      background_work=background_work),
                            base_url="http://127.0.0.1")


def test_discovery_page_lists_pooled_track(store):
    store.discovery.upsert_discovered_track("a|x", "v1", "Cold Song", "Artist", "Alb", None, "house", "2020",
                                  "r", 100.0)
    store.discovery.mark_offered("track", ["a|x"], 200.0)
    _, c = _client(store)
    r = c.get("/discovery")
    assert r.status_code == 200
    assert "Cold Song" in r.text


def test_discovery_add_route_is_removed_without_rating_a_track(store):
    store.discovery.upsert_discovered_track("a|x", "v1", "Cold Song", "Artist", "Alb", None, None, None, "r", 100.0)
    fake, c = _client(store)
    r = c.post("/discovery/add", data={"kind": "track", "id": "a|x"})
    assert r.status_code == 404
    assert fake.rated == []
    page = c.get('/discovery').text
    assert 'Cold Song' in page
    assert '/discovery/add' not in page and 'Add to Liked Music' not in page


@pytest.fixture
def fragment_library(tmp_path, monkeypatch, native_sql_calls):
    # Counts are queried from actual SQL. This read-only consumer does not own
    # ingestion, snapshot construction or concurrent-reader admission.
    with bounded_consumer_schema(()) as schema:
        with _file_consumer_store(tmp_path, schema) as store:
            with reuse_reporting_reader(store, monkeypatch):
                yield store


@pytest.fixture
def discovery_fragment_routes(monkeypatch, without_metadata_providers):
    from fastapi import APIRouter
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, discovery, home_discovery
    from yt_playlist.web.routes.home_views import HomeViews

    # Retain actual fragment admission/rendering and the pool page. Unrelated
    # transport routes and metadata-provider wiring are below these requests.
    def build(ctx):
        return [app_update.build(ctx), audio_vibes.build(ctx), discovery.build(ctx),
                home_discovery.build(ctx, HomeViews(ctx))]

    monkeypatch.setattr(webapp, 'build_all', build)
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())


def test_fragment_loads_do_not_count_as_album_or_artist_views(fragment_library, discovery_fragment_routes):
    from tests.home_fixture_support import returning_listener

    store = fragment_library
    returning_listener(store, 'mixes')
    store.discovery.upsert_discovered_album("album", "Artist", "Unseen album", "2026", None, 100.0)
    store.discovery.upsert_discovered_artist("New artist", 1.0, [], [], None, 100.0)
    _, c = _client(store, background_work=False)
    with c:
        for _ in range(3):
            assert c.get("/home/discover").status_code == 200
            assert c.get("/home/new-artists").status_code == 200
        assert store.discovery.get_discovered_albums()[0]["offered_count"] == 0
        assert store.discovery.get_discovered_artists()[0]["offered_count"] == 0
        assert "0h ago" in c.get("/discovery").text


def test_visible_tile_endpoint_counts_once_and_validates_kind(store):
    from uuid import uuid4

    store.discovery.upsert_discovered_album("album", "Artist", "Album", "2026", None, 100.0)
    _, c = _client(store)
    payload = {"kind": "album", "ids": ["album"], "view_id": str(uuid4()), "offer_id": "home-discover:1"}
    assert c.post("/discovery/impressions", json=payload).status_code == 204
    assert c.post("/discovery/impressions", json=payload).status_code == 204
    assert store.discovery.get_discovered_albums()[0]["offered_count"] == 1
    payload["kind"] = "anything"
    assert c.post("/discovery/impressions", json=payload).status_code == 422


def test_saved_metadata_is_visible_without_queue_or_provider_details(store):
    store.discovery.upsert_discovered_track("cold", "v", "Cold Song", "Artist", "Album", None,
                                  "House", "2020", "album", 100,
                                  audio={"bpm": 128.0, "energy": .8, "danceability": .7})
    store.enrichment_state.record_enrichment_attempt("cold", "musicbrainz", {"genre": "House", "year": "2020"}, now=200)
    store.enrichment_state.record_enrichment_attempt("cold", "deezer", {}, now=201)
    store.enrichment_state.record_enrichment_attempt("cold", "acousticbrainz", {}, retry=True, now=202)
    _, client = _client(store)
    page = client.get("/discovery").text
    for text in ("House", "2020"):
        assert text in page
    assert "Energy 0.8" not in page
    assert "Queued for enrichment" not in page and "Provider details" not in page


def test_track_charts_count_saved_fields_and_ignore_completion_stamps():
    from yt_playlist.web.routes.discovery import track_pool_summary

    summary = track_pool_summary([
        {"genre": "House", "year": "1999", "audio": {"energy": 0}, "last_enriched": None},
        {"genre": "house", "year": "1991", "audio": {}, "last_enriched": 100},
        {"genre": None, "year": "invalid", "audio": {}, "last_enriched": 100},
        {"genre": "Jazz", "year": "2026", "audio": {}, "last_enriched": None},
    ])
    assert [(r["label"], r["count"]) for r in summary["genres"]] == [("House", 2), ("Jazz", 1), ("No genre", 1)]
    assert [(r["label"], r["count"]) for r in summary["eras"]] == [("1990s", 2), ("2020s", 1), ("No year", 1)]
    assert [(r["label"], r["count"]) for r in summary["gaps"]] == [("No genre", 1), ("No year", 1)]
    assert summary["without_metadata"] == 1
    assert summary["genres"][0]["pct"] == 50
