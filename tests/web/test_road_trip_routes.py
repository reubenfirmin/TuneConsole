from collections import Counter
import json
import re
import threading
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import numpy as np
import pytest

from fastapi.testclient import TestClient

from yt_playlist.controllers.road_trip_transitions import RoadTripFacts
from tests import road_trip_support as road_trip_rec
from yt_playlist.rec import road_trip_candidates as candidates
from yt_playlist.rec import scorecard
from yt_playlist.rec.road_trip_state import ROW_FIELDS
from yt_playlist.web.routes import road_trip as road_trip_route
from yt_playlist.repos.base import GENERATED_GROUP
from yt_playlist.web.app import create_app
from yt_playlist.util.matching import identity_key
from tests.conftest import FakeClient, _track
from tests.road_trip_support import dispatch_route_workers, route_worker_dispatch
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import (
    bounded_consumer_schema, initialize_consumer, native_sql_calls,
    reuse_reporting_reader, without_query_timing,
)
from yt_playlist.repos import schema_inspection
from yt_playlist.composition.store import Store
from yt_playlist.library import recording_playlists
from yt_playlist.library import generated_acquisition as playlist_generated


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(autouse=True)
def road_trip_http(monkeypatch):
    from yt_playlist.providers import genres
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import audio_vibes

    monkeypatch.setattr(webapp, 'build_all',
                        lambda ctx: [road_trip_route.build(ctx), audio_vibes.build(ctx)])
    monkeypatch.setattr(genres, 'configure', lambda *args, **kwargs: None)


@pytest.fixture(scope='module')
def road_trip_schema():
    entries = (('rock', 'Rock'), ('pop', 'Pop'), ('jazz', 'Jazz'), ('funk', 'Funk'),
               ('metal', 'Metal'), ('synthpop', 'Synth-Pop'),
               ('alternative rock', 'Alternative Rock'), ('indie rock', 'Indie Rock'),
               ('singer-songwriter', 'Singer-Songwriter'))
    with bounded_consumer_schema(entries) as schema:
        yield schema


@pytest.fixture
def store(tmp_path, road_trip_schema, monkeypatch):
    database = Store(tmp_path / 'road-trip.db')
    database._road_trip_test_contexts = []
    try:
        database.conn.execute('PRAGMA synchronous=OFF')
        initialize_consumer(database, road_trip_schema)
        database.conn.execute('PRAGMA wal_autocheckpoint=0')
        with reuse_reporting_reader(database, monkeypatch), schema_inspection.reuse_tables(database.conn):
            yield database
    finally:
        # These transport checks deliberately omit the TestClient lifespan.
        # Drain their real coordinator before pytest removes the file fixture.
        for ctx in database._road_trip_test_contexts:
            ctx.work.close_admission()
            ctx.work.coordinator.shutdown()
            assert ctx.work.coordinator.join(10)
        database.conn.close()


def _app(store, client=None, monkeypatch=None):
    iid = store.accounts.upsert_account("main", None, True)
    if monkeypatch is not None:
        # Run the "fill in their half" worker inline, so a build is complete when the POST returns.
        # Its own staging is covered by test_build_returns_your_half_immediately below.
        dispatch_route_workers(monkeypatch, lambda fn: fn())
    app = create_app(store, lambda: {iid: client or FakeClient()}, now_fn=lambda: 1000.0)
    if hasattr(store, '_road_trip_test_contexts'):
        store._road_trip_test_contexts.append(app.state.ctx)
    return TestClient(app, base_url="http://127.0.0.1"), iid


def _stub_pools(monkeypatch, store=None, own_count=20, other_count=20):
    """A library of 5-minute songs on your side and a matching pool on theirs, so no route test
    touches the network. Your side is stubbed at the library query, theirs at the per-input fetch."""
    songs = [{"key": identity_key(f"Mine {i}", f"Mine Artist {i}"), "video_id": f"m{i}", "title": f"Mine {i}",
              "artist": f"Mine Artist {i}", "album": "", "thumbnail": None, "duration": 300,
              "genre": "Rock", "year": 1990, "liked": False} for i in range(own_count)]
    if store is not None:
        seed_publication_subjects(store, [{**song, 'duration_s': song['duration']} for song in songs])
        monkeypatch.setattr(store.rec_query, "library_songs", lambda: songs)
        monkeypatch.setattr(store.rec_query, "play_counts", lambda: {song['key']: i for i, song in enumerate(songs)})

    def songs_fn(client, kind, name, cap, store=None, decade=None):
        rows = [{"video_id": f"t{i}", "title": f"Theirs {i}", "artist": f"Their Artist {i}",
                 "album": "", "thumbnail": None, "duration": 300, "genre": "synthpop"}
                for i in range(other_count)]
        return rows[:cap], []

    monkeypatch.setattr(candidates, "other_input_songs", songs_fn)
    monkeypatch.setattr(candidates, "_facts",
                        lambda title, artist: {"popularity": 900 - int(title.split()[-1]),
                                               "year": 1980, "genre": "synthpop", "duration": 300})


def _recipe(store, **kw):
    return store.road_trip.save_road_trip_recipe(None, kw.get("name", "Beach Run"), kw.get("own_pct", 50),
                                kw.get("artists", ["Tame Impala"]), kw.get("genres", []),
                                kw.get("target_minutes", 30),
                                1000.0, familiarity_pct=kw.get("familiarity_pct", 50))


def _remember_draft(client, draft):
    """Let the provider fake confirm the tracks shown in the saved draft."""
    client._catalog.update({track['video_id']: _track(track['video_id'], track['title'],
                                                    track['artist'], track['duration'])
                            for track in road_trip_rec.draft_tracks(draft)})


def _editor_recipe_id(html):
    initial = re.search(r'roadTripForm\((?=\{)', html)
    assert initial, 'The response contains the recipe editor'
    recipe, _ = json.JSONDecoder().raw_decode(html, initial.end())
    return recipe['id']


def _recipe_form(store, recipe_id, **changes):
    """Submit the same complete saved recipe fields as the shipped editor."""
    recipe = store.road_trip.get_road_trip_recipe(recipe_id)
    recipe = {**recipe, 'artists': list(recipe.get('artist_refs') or recipe['artists']), **changes}
    return {key: json.dumps(recipe.get(key) or []) if key in ('artists', 'genres', 'blacklist_genres')
            else str(recipe[key]) for key in (
                'id', 'name', 'own_pct', 'familiarity_pct', 'target_minutes',
                'artists', 'genres', 'blacklist_genres')}


def test_road_trip_page_renders(store):
    c, _ = _app(store)
    r = c.get("/road_trip")
    assert r.status_code == 200
    assert "Road Trip" in r.text
    assert 'Allow multiple versions' not in r.text
    assert '"blend_available": true' in r.text
    fresh = c.post("/road_trip/new")
    assert fresh.status_code == 200
    assert '"blend_available": true' in fresh.text





def test_draft_serving_and_generated_save_are_measured_without_counting_progress_polls(store, monkeypatch):
    from yt_playlist.composition.playback_feedback import drain
    c, _ = _app(store, monkeypatch=monkeypatch)
    _stub_pools(monkeypatch, store)
    rid = _recipe(store)
    assert c.post(f"/road_trip/recipes/{rid}/build").status_code == 200
    store._road_trip_test_contexts[-1].work.command(drain, store)
    assert store.playback_feedback.pending() == 0
    draft = store.road_trip.get_road_trip_draft(rid)
    impressions, _ = store.rec_ledger.scorecard_inputs(999, 1001)
    rows = sorted((row for row in impressions if row['surface'] == 'road_trip'), key=lambda row: row['rank'])
    tracks = road_trip_rec.draft_tracks(draft)
    expected = [identity_key(t['title'], t['artist']) if t['video_id'].startswith('m')
                else '@unresolved-video:' + t['video_id'] for t in tracks]
    assert [r["identity_key"] for r in rows] == expected
    traces = [store.rec_ledger.served_recommendation_inputs(row['id'])[0]['provenance'] for row in rows]
    assert [trace['candidate']['video_id'] for trace in traces] == [t['video_id'] for t in tracks]
    assert any(key.startswith('@unresolved-video:') for key in expected)
    assert rows
    before = scorecard.recommendation_scorecard(store, 999, 1001)["impressions"]
    for _ in range(3):
        assert c.get(f"/road_trip/draft/{rid}/progress").status_code == 200
    assert scorecard.recommendation_scorecard(store, 999, 1001)["impressions"] == before
    response = c.post(f"/road_trip/draft/{rid}/save")
    assert response.status_code == 200 and "Couldn't save" not in response.text
    store._road_trip_test_contexts[-1].work.command(drain, store)
    assert store.playback_feedback.pending() == 0
    pid = int(store.road_trip.get_road_trip_recipe(rid)['last_playlist_id'].split(':')[1])
    assert [t['video_id'] for t in store.charts.playlist_tracks_detail(pid)] == [t['video_id'] for t in tracks]
    score = scorecard.recommendation_scorecard(store, 999, 1001)
    assert score["save"] == len(rows) and score["conversion"] == 0
    assert score["by_ownership"]["cold"]["impressions"] > 0

def test_reopening_and_saving_repairs_passenger_genre_membership(store, monkeypatch):
    seeds = ["Weezer", "We Were Promised Jetpacks", "Staind"]
    client = FakeClient(catalog={name: _track(name, name, name, 300) for name in seeds})
    c, _ = _app(store, client)
    rid = _recipe(store, own_pct=0, artists=seeds, target_minutes=15)
    state = road_trip_rec.start_draft(store, store.road_trip.get_road_trip_recipe(rid), 1000, seed=7)
    state.update(revision=uuid4().hex, building=False, pending=[], done_inputs=list(seeds),
                 artist_contexts={})
    for name, genre in zip(seeds, ["Alternative Rock", "Indie Rock", "Alternative Rock"]):
        state["artist_contexts"][name] = {"genre": genre, "year": None, "related": []}
        candidate = candidates._candidate(name, name, name, "", None, 300, "theirs", genre, None)
        candidate.update(input=name, cluster_genre="Alternative Rock", anchors=seeds, score=1)
        state["pool"].append(candidate)
    stale = candidates._candidate("old", "Old singer song", "Old Singer", "", None, 300,
                                     "theirs", "Singer-Songwriter", None)
    stale["input"] = "Removed Artist"
    state["pool"].append(stale)
    state["picked"] = [{k: row[k] for k in ROW_FIELDS} for row in state["pool"]]
    state["picks"] = [row["video_id"] for row in state["picked"]]
    state["axes"]["theirs"] = [{"key": "genre:" + genre, "kind": "genre", "name": genre,
                                "share": .33, "target": None, "artists": seeds}
                               for genre in ("Alternative Rock", "Indie Rock", "Singer-Songwriter")]
    store.road_trip.save_road_trip_draft(rid, state, 1000)

    html = c.get("/road_trip").text

    labels = [set(label.split(', ')) for label in re.findall(r'Like ([A-Z][^<]{0,100})</small>', html)]
    assert {'Weezer', 'Staind'} in labels
    assert "Like We Were Promised Jetpacks</small>" in html
    assert "Like Weezer, We Were Promised Jetpacks" not in html
    assert '<span class="rt-picked-col-title">Genres</span>' in html
    assert "Old singer song" not in html
    assert c.post(f"/road_trip/draft/{rid}/save").status_code == 200
    saved = store.road_trip.get_road_trip_draft(rid)
    assert set(saved["picks"]) == set(seeds)
    assert {row["video_id"] for row in saved["pool"]} == set(seeds)
    assert {row["video_id"] for row in saved["picked"]} == set(seeds)
    pid = int(saved['saved_playlist_id'].split(':')[1])
    assert [track['video_id'] for track in store.charts.playlist_tracks_detail(pid)] == saved['picks']
    reopened = c.get("/road_trip")
    assert reopened.status_code == 200 and "Old singer song" not in reopened.text
    steered = c.post('/road_trip/recipes', data=_recipe_form(store, rid, own_pct=0, familiarity_pct=75))
    assert steered.status_code == 200 and "Old singer song" not in steered.text
    current = store.road_trip.get_road_trip_draft(rid)
    assert set(current["picks"]) == set(seeds)
    assert {row["video_id"] for row in current["pool"]} == set(seeds)
    assert {row["video_id"] for row in current["picked"]} == set(seeds)
    assert current["saved_playlist_id"] == saved["saved_playlist_id"]


def test_new_route_is_a_library_action_and_hides_the_active_draft(store):
    c, _ = _app(store)
    rid = _recipe(store)
    store.road_trip.save_road_trip_draft(rid, {"revision": uuid4().hex, "name": "Old draft", "stats": {}, "picked": []}, 1000.0)

    html = c.post("/road_trip/new").text

    assert "Build a route" not in html       # the mixer is the creation surface, not a CRUD heading
    assert "Old draft" not in html
    assert 'placeholder="Route name (optional)"' in html


def test_save_list_and_delete_recipe(store):
    c, _ = _app(store)
    r = c.post("/road_trip/recipes", data={
        "name": "Beach Run", "own_pct": "60", "familiarity_pct": "80", "target_minutes": "240",
        "artists": json.dumps(["Tame Impala"]), "genres": json.dumps(["synthpop"]),
        "blacklist_genres": json.dumps(["Metal"])})
    assert r.status_code == 200
    assert "Beach Run" in r.text
    recipes = store.road_trip.list_road_trip_recipes()
    assert len(recipes) == 1
    assert recipes[0]["own_pct"] == 60 and recipes[0]["familiarity_pct"] == 80
    assert recipes[0]["blacklist_genres"] == ["Metal"]
    rid = recipes[0]["id"]

    r = c.delete(f"/road_trip/recipes/{rid}")
    assert r.status_code == 200
    assert store.road_trip.list_road_trip_recipes() == []


def test_build_makes_an_on_screen_draft_and_touches_no_playlist(native_sql_calls, store, monkeypatch):
    _stub_pools(monkeypatch, store)
    client = FakeClient()
    c, _ = _app(store, client, monkeypatch)
    rid = _recipe(store)

    r = c.post(f"/road_trip/recipes/{rid}/build")

    assert r.status_code == 200
    assert "Save playlist" in r.text
    assert client.created == []
    state = store.road_trip.get_road_trip_draft(rid)
    assert state["stats"]["own_count"] == state["stats"]["their_count"] == 3   # 30 min, 50/50
    assert "Mine 0" in r.text or any("Mine" in t["title"] for t in road_trip_rec.draft_tracks(state))


def test_a_thin_blend_pool_explains_the_missing_song_share(native_sql_calls, store, monkeypatch):
    _stub_pools(monkeypatch, store, own_count=2)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store, genres=["Rock"], target_minutes=60)

    response = c.post(f"/road_trip/recipes/{rid}/build")

    assert response.status_code == 200
    assert 'rt-queue-notes' not in response.text
    assert 'short of the requested' not in response.text
    state = store.road_trip.get_road_trip_draft(rid)
    assert state["stats"]["blend_count"] == 2
    assert len(state["picked"]) == 12


def test_build_returns_your_half_immediately_then_fills_in_theirs(store, monkeypatch):
    """Pressing Build must not block on YouTube: the response already carries a playlist of your
    tracks, and their half arrives afterwards, one input at a time."""
    _stub_pools(monkeypatch, store)
    workers = []
    dispatch_route_workers(monkeypatch, workers.append)     # hold the worker back
    c, _ = _app(store)
    rid = _recipe(store, artists=["Tame Impala", "MGMT"])

    r = c.post(f"/road_trip/recipes/{rid}/build")

    assert "Mine 0" in r.text or "rt-row" in r.text
    mid_build = store.road_trip.get_road_trip_draft(rid)
    assert mid_build["building"] is True
    assert mid_build["stats"]["own_count"] > 0          # your side is already on screen
    assert mid_build["stats"]["their_count"] == 0        # theirs hasn't been fetched yet
    assert [p["name"] for p in mid_build["pending"]] == ["Tame Impala", "MGMT"]
    assert "Adding their tracks" in r.text               # and the page says so, and polls
    assert "/progress" in r.text

    from yt_playlist.composition.update_composition import acquire_shutdown as acquire_restart_locks
    ctx = c.app.state.ctx
    assert acquire_restart_locks(ctx)[0] is None
    assert "road_trip" in ctx.work.active

    workers[0]()                                         # let the background worker run
    assert ctx.work.wait(0)
    ctx.work.open()

    done = store.road_trip.get_road_trip_draft(rid)
    assert done["building"] is False and done["pending"] == []
    assert done["stats"]["their_count"] > 0
    assert "Save playlist" in c.get(f"/road_trip/draft/{rid}/progress").text


def test_rebuilding_gives_a_different_playlist(store, monkeypatch):
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store)

    runs = []
    for _ in range(4):
        c.post(f"/road_trip/recipes/{rid}/build")
        runs.append(tuple(store.road_trip.get_road_trip_draft(rid)["picks"]))

    assert len(set(runs)) == 4


def test_build_without_an_account_uses_the_same_library_tracks(store, monkeypatch):
    _stub_pools(monkeypatch, store)
    app = create_app(store, lambda: {}, now_fn=lambda: 1000.0)
    c = TestClient(app, base_url="http://127.0.0.1")
    rid = _recipe(store)

    r = c.post(f"/road_trip/recipes/{rid}/build")

    assert 'Save playlist' in r.text
    draft = store.road_trip.get_road_trip_draft(rid)
    assert draft['picked'] and not draft['building']
    assert all(track['source'] == 'mine' for track in draft['picked'])


def test_build_missing_recipe_404s(store):
    c, _ = _app(store)
    assert c.post("/road_trip/recipes/999/build").status_code == 404


def test_mix_slider_repicks_without_rebuilding(native_sql_calls, store, monkeypatch):
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store)
    c.post(f"/road_trip/recipes/{rid}/build")

    before = store.road_trip.get_road_trip_draft(rid)
    r = c.post('/road_trip/recipes', data=_recipe_form(store, rid, own_pct=100, familiarity_pct=75))

    assert r.status_code == 200
    state = store.road_trip.get_road_trip_draft(rid)
    assert state["own_pct"] == 100
    assert state["stats"]["their_count"] == 0
    recipe = store.road_trip.get_road_trip_recipe(rid)
    assert recipe['own_pct'] == 100 and recipe['familiarity_pct'] == state['familiarity_pct'] == 75
    assert state['seed'] == before['seed'] and state['pool'] == before['pool']
    selection = state['picks']
    c.post('/road_trip/recipes', data=_recipe_form(store, rid))
    assert store.road_trip.get_road_trip_draft(rid)['picks'] == selection


def test_recipe_balance_updates_saved_recipe_and_draft_at_both_extremes(native_sql_calls, store, monkeypatch):
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store)
    c.post(f"/road_trip/recipes/{rid}/build")

    c.post('/road_trip/recipes', data=_recipe_form(store, rid, own_pct=100))

    state = store.road_trip.get_road_trip_draft(rid)
    assert state["own_pct"] == 100
    assert state["stats"]["their_count"] == 0

    assert store.road_trip.get_road_trip_recipe(rid)['own_pct'] == 100
    c.post('/road_trip/recipes', data=_recipe_form(store, rid, own_pct=0))
    assert store.road_trip.get_road_trip_draft(rid)["stats"]["own_count"] == 0
    assert store.road_trip.get_road_trip_recipe(rid)['own_pct'] == 0


def test_editing_the_recipe_steers_the_draft_in_place(native_sql_calls, store, monkeypatch):
    """The form is a control panel, not a create dialog: editing the recipe a draft is showing
    re-steers that draft rather than starting a new one."""
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store, artists=["Tame Impala"], target_minutes=30)
    c.post(f"/road_trip/recipes/{rid}/build")
    before = store.road_trip.get_road_trip_draft(rid)
    assert before["stats"]["minutes"] <= 35

    r = c.post("/road_trip/recipes", data={
        "id": str(rid), "name": "Beach Run", "own_pct": "50", "familiarity_pct": "50",
        "target_minutes": "60", "artists": json.dumps(["Tame Impala"]), "genres": json.dumps([])})

    assert r.status_code == 200
    after = store.road_trip.get_road_trip_draft(rid)
    assert after["target_minutes"] == 60                 # the same draft, re-steered
    assert after["stats"]["minutes"] > before["stats"]["minutes"]
    assert after["seed"] == before["seed"]                # not a rebuild
    assert len(store.road_trip.list_road_trip_recipes()) == 1        # and not a second recipe


def test_added_genre_is_balanced_before_discovery_and_can_grow_a_full_pool(native_sql_calls, store, monkeypatch):
    c, _ = _app(store)
    genres = ["Rock", "Pop", "Jazz"]
    rid = _recipe(store, own_pct=0, artists=[], genres=genres, target_minutes=100)
    state = road_trip_rec.start_draft(store, store.road_trip.get_road_trip_recipe(rid), 1000, seed=7)
    state["pool"] = [candidates._candidate(
        f"old-{i}", f"Old {i}", f"Old Artist {i}", "", None, 300, "theirs", genres[i % 3], 1995)
        for i in range(state["other_limit"])]
    for row in state["pool"]:
        row.update(score=1, input=row["genre"])
    state["targets"]["theirs"] = {"genre:" + g: p for g, p in zip(genres, [.6, .3, .1])}
    state["done_inputs"] = genres.copy()
    road_trip_rec.finish_draft(state, store, 1000)
    state['revision'] = uuid4().hex
    store.road_trip.save_road_trip_draft(rid, state, 1000)
    held = []
    dispatch_route_workers(monkeypatch, held.append)
    monkeypatch.setattr(candidates, "artist_genre", lambda *args: None)
    monkeypatch.setattr(candidates, "_facts", lambda *args: {"popularity": 500, "year": 1995})
    monkeypatch.setattr(candidates, "other_input_songs", lambda *args: ([
        {"video_id": f"funk-{i}", "title": f"Funk {i}", "artist": f"Funk Artist {i}", "album": "",
         "thumbnail": None, "duration": 300, "genre": "Funk"} for i in range(8)], []))
    data = {"id": str(rid), "name": "Beach Run", "own_pct": "0", "target_minutes": "100",
            "artists": "[]", "genres": json.dumps(genres + ["Funk"])}
    try:
        html = c.post("/road_trip/recipes", data=data).text
        waiting = store.road_trip.get_road_trip_draft(rid)
        expected = {"genre:Rock": .45, "genre:Pop": .23, "genre:Jazz": .07, "genre:Funk": .25}
        assert waiting["targets"]["theirs"] == expected
        assert waiting["building"] and held
        assert not any(row["genre"] == "Funk" for row in waiting["pool"])
        assert waiting["other_limit"] > len(waiting["pool"])
        assert 'aria-label="Funk"' in html
        assert 'aria-busy="true"' in html
    finally:
        for worker in held:
            worker()
    done = store.road_trip.get_road_trip_draft(rid)
    assert done["targets"]["theirs"] == expected
    assert any(row["genre"] == "Funk" for row in done["picked"])
    data["genres"] = json.dumps(genres)
    c.post("/road_trip/recipes", data=data)
    removed = store.road_trip.get_road_trip_draft(rid)
    assert "genre:Funk" not in removed["targets"]["theirs"]
    assert not any(row["genre"] == "Funk" for row in removed["pool"])


def test_adding_an_artist_automatically_adds_and_balances_its_genre(native_sql_calls, store, monkeypatch):
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store)
    c.post(f"/road_trip/recipes/{rid}/build")
    held = []
    dispatch_route_workers(monkeypatch, held.append)
    monkeypatch.setattr(candidates, "artist_genre",
                        lambda store, name: "Alternative Rock" if name == "Weezer" else None)
    data = {"id": str(rid), "name": "Beach Run", "own_pct": "50", "target_minutes": "30",
            "artists": json.dumps(["Tame Impala", "Weezer"]), "genres": "[]"}
    try:
        html = c.post("/road_trip/recipes", data=data).text
        assert store.road_trip.get_road_trip_recipe(rid)["genres"] == ["Alternative Rock"]
        waiting = store.road_trip.get_road_trip_draft(rid)
        assert waiting["targets"]["theirs"]["genre:Alternative Rock"] == .5
        assert 'aria-label="Alternative Rock"' in html
        # A deliberate removal on a later edit must not be undone by the existing artist.
        c.post("/road_trip/recipes", data=data)
        assert store.road_trip.get_road_trip_recipe(rid)["genres"] == []
    finally:
        for worker in held:
            worker()


def test_removing_an_artist_takes_their_tracks_out_of_the_draft(native_sql_calls, store, monkeypatch):
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store, artists=["Tame Impala"])
    c.post(f"/road_trip/recipes/{rid}/build")
    assert store.road_trip.get_road_trip_draft(rid)["stats"]["their_count"] > 0

    c.post("/road_trip/recipes", data={
        "id": str(rid), "name": "Beach Run", "own_pct": "50", "familiarity_pct": "50",
        "target_minutes": "30", "artists": json.dumps([]), "genres": json.dumps([])})

    state = store.road_trip.get_road_trip_draft(rid)
    assert [c_ for c_ in state["pool"] if c_["source"] == "theirs"] == []
    assert state["stats"]["their_count"] == 0


def test_edit_loads_a_recipe_into_the_form(store):
    c, _ = _app(store)
    rid = _recipe(store, name="Ski Trip")
    r = c.post(f"/road_trip/recipes/{rid}/edit")
    assert r.status_code == 200
    assert "Ski Trip" in r.text
    assert "Editing" in r.text or "roadTripForm" in r.text


@pytest.mark.parametrize('selection', ['unbuilt', 'discarded', 'newly_saved'])
def test_explicit_recipe_without_draft_never_shows_another_draft(native_sql_calls, store, monkeypatch, selection):
    _stub_pools(monkeypatch, store)
    client, _ = _app(store, monkeypatch=monkeypatch)
    first = _recipe(store, name='First route')
    client.post(f'/road_trip/recipes/{first}/build')
    if selection == 'newly_saved':
        response = client.post('/road_trip/recipes', data={
            'name': 'Second route', 'artists': '[]', 'genres': '[]', 'target_minutes': '30'})
        second = next(r['id'] for r in store.road_trip.list_road_trip_recipes() if r['name'] == 'Second route')
    else:
        second = _recipe(store, name='Second route')
        if selection == 'discarded':
            client.post(f'/road_trip/recipes/{second}/build')
            deleted = client.delete(f'/road_trip/draft/{second}')
            assert deleted.status_code == 200
            assert _editor_recipe_id(deleted.text) == second
            assert 'rt-draft-' not in deleted.text
        response = client.post(f'/road_trip/recipes/{second}/edit')
    assert response.status_code == 200
    assert _editor_recipe_id(response.text) == second
    assert 'rt-draft-' not in response.text
    assert 'class="rt-row ' not in response.text
    assert f'/road_trip/draft/{first}/' not in response.text
    assert store.road_trip.get_road_trip_draft(first) is not None
    assert store.road_trip.get_road_trip_draft(second) is None
    # Initial page renders the latest existing draft directly.
    initial = client.get('/road_trip')
    assert f'id="rt-draft-{first}"' in initial.text
    assert _editor_recipe_id(initial.text) == first


def test_explicit_recipe_switch_preserves_each_existing_draft(native_sql_calls, store, monkeypatch):
    _stub_pools(monkeypatch, store)
    client, _ = _app(store, monkeypatch=monkeypatch)
    first = _recipe(store, name='First route')
    second = _recipe(store, name='Second route')
    for recipe in (first, second):
        assert client.post(f'/road_trip/recipes/{recipe}/build').status_code == 200
    for selected, other in ((first, second), (second, first), (first, second)):
        response = client.post(f'/road_trip/recipes/{selected}/edit')
        assert f'id="rt-draft-{selected}"' in response.text
        assert _editor_recipe_id(response.text) == selected
        assert f'/road_trip/draft/{other}/' not in response.text


def test_tilting_a_genre_to_zero_drops_it_from_the_playlist(native_sql_calls, store, monkeypatch):
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store)
    c.post(f"/road_trip/recipes/{rid}/build")
    # Sliders are labelled by genre FAMILY (synthpop lives under one), so read the axis off the draft
    # rather than assuming the sub-genre name.
    axis = next(a["key"] for a in store.road_trip.get_road_trip_draft(rid)["axes"]["theirs"]
                if a["kind"] == "genre")

    r = c.post(f"/road_trip/draft/{rid}/tilt", data={"party": "theirs", "axis": axis, "share": "0"})

    assert r.status_code == 200
    state = store.road_trip.get_road_trip_draft(rid)
    assert state["stats"]["their_count"] == 0
    assert axis in {a["key"] for a in state["axes"]["theirs"]}   # slider stays put

    c.post(f"/road_trip/draft/{rid}/unpin", data={"party": "theirs", "axis": axis})
    assert store.road_trip.get_road_trip_draft(rid)["stats"]["their_count"] > 0


def test_library_genre_slider_counts_yours_and_blend_together(store, monkeypatch):
    library = []
    for group, genre, count in [('blend', 'Rock', 14), ('own', 'Rock', 20), ('own', 'Jazz', 20)]:
        for index in range(count):
            video = f'{group}-{genre}-{index}'
            artist = 'Passenger Artist' if group == 'blend' else f'Artist {video}'
            library.append(dict(key=video, video_id=video, title=video, artist=artist, genre=genre,
                                year=1995, duration=240, album='', thumbnail=None, liked=False))
    guests = [dict(video_id=f'guest-{i}', title=f'Guest Song {i}', artist=f'Guest Artist {i}',
                   genre='Pop', album='', thumbnail=None, duration=240) for i in range(20)]
    seed_publication_subjects(store, [{**row, 'duration_s': row['duration']} for row in library])
    monkeypatch.setattr(type(store.rec_query), 'library_songs', lambda self: library)
    monkeypatch.setattr(candidates, 'other_input_songs', lambda *_a, **_kw: (guests, []))
    monkeypatch.setattr(candidates, '_facts', lambda *_a: {'genre': 'Pop', 'year': 1995, 'duration': 240})
    monkeypatch.setattr('yt_playlist.controllers.road_trip_drafts.random.randrange', lambda *_a: 7)
    client, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store, artists=['Passenger Artist'], target_minutes=48)
    assert client.post(f'/road_trip/recipes/{rid}/build').status_code == 200

    for share in ('50', '25'):
        response = client.post(f'/road_trip/draft/{rid}/tilt', data={
            'party': 'mine', 'axis': 'genre:Rock', 'share': share})
        assert response.status_code == 200
        draft = store.road_trip.get_road_trip_draft(rid)
        assert Counter(row['mix_source'] for row in draft['picked']) == {'yours': 4, 'blend': 4, 'theirs': 4}
        assert Counter(row['genre'] for row in draft['picked'] if row['source'] == 'mine') == {'Rock': 4, 'Jazz': 4}
        assert draft['stats']['minutes'] == 48 and draft['stats']['short'] == {}
        assert 'fell short' not in response.text


def test_a_slider_past_the_pool_kicks_off_a_search(native_sql_calls, store, monkeypatch):
    """Dragging a genre past what was drawn queues YouTube searches and keeps the panel polling,
    rather than settling for the pool it happens to have."""
    _stub_pools(monkeypatch, store, other_count=1)     # one 5-min track against a 15-min half
    held = []
    c, _ = _app(store)
    rid = _recipe(store)
    dispatch_route_workers(monkeypatch, lambda fn: fn())     # build inline
    c.post(f"/road_trip/recipes/{rid}/build")
    axis = next(a["key"] for a in store.road_trip.get_road_trip_draft(rid)["axes"]["theirs"]
                if a["kind"] == "genre")
    dispatch_route_workers(monkeypatch, held.append)          # hold the widening worker

    r = c.post(f"/road_trip/draft/{rid}/tilt", data={"party": "theirs", "axis": axis, "share": "100"})

    assert r.status_code == 200
    state = store.road_trip.get_road_trip_draft(rid)
    assert state["pending"] and all(p["want"] == axis for p in state["pending"])
    assert held, "the search should have been handed to the background worker"
    assert "Adding their tracks" in r.text
    assert '<span class="rt-picked-col-title">Genres</span>' in r.text
    assert 'x-data=\'roadTripBalance(' in r.text
    assert 'aria-busy="true"' in r.text
    assert "Updating the mix…" not in r.text


def test_crossing_out_a_slot_refills_it(store, monkeypatch):
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store)
    c.post(f"/road_trip/recipes/{rid}/build")
    before = list(store.road_trip.get_road_trip_draft(rid)["picks"])

    r = c.post(f"/road_trip/draft/{rid}/slot/1")

    assert r.status_code == 200
    after = store.road_trip.get_road_trip_draft(rid)["picks"]
    assert len(after) == len(before)
    assert after[1] != before[1] and after[0] == before[0]
    assert before[1] in store.road_trip.get_road_trip_draft(rid)["banned"]


def test_shuffle_redraws_from_the_same_pool(native_sql_calls, store, monkeypatch):
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store)
    c.post(f"/road_trip/recipes/{rid}/build")
    before = store.road_trip.get_road_trip_draft(rid)

    c.post(f"/road_trip/draft/{rid}/shuffle")

    after = store.road_trip.get_road_trip_draft(rid)
    assert after["picks"] != before["picks"]
    assert [c["video_id"] for c in after["pool"]] == [c["video_id"] for c in before["pool"]]


def test_saving_the_draft_creates_the_generated_playlist(native_sql_calls, store, monkeypatch):
    _stub_pools(monkeypatch, store)
    client = FakeClient()
    c, _ = _app(store, client, monkeypatch)
    rid = _recipe(store)
    c.post(f"/road_trip/recipes/{rid}/build")
    draft = store.road_trip.get_road_trip_draft(rid)
    picks = draft["picks"]
    _remember_draft(client, draft)

    r = c.post(f"/road_trip/draft/{rid}/save", data={"launch_id": "road-trip-success"})

    assert r.status_code == 200
    recipe = store.road_trip.get_road_trip_recipe(rid)
    assert recipe["last_playlist_id"] is not None
    assert client.created == [] and client.added == []
    assert store.road_trip.get_road_trip_draft(rid)["saved_playlist_id"] == recipe["last_playlist_id"]
    playlist = store.playlists.get_playlist(int(recipe['last_playlist_id'].split(':')[1]))
    assert store.playlists.is_quarantined_playlist(playlist.playlist_scope_id)
    assert f'window.location.assign("/playlist/{playlist.id}")' in r.text
    assert f'data-generated-playlist="{playlist.id}"' in r.text
    assert [t['video_id'] for t in store.charts.playlist_tracks_detail(playlist.id)] == picks
    assert 'genComplete("road-trip-success", false)' in r.text
    assert f'window.tcPlayPlaylist({playlist.id})' in r.text


def test_saving_uses_common_playlist_playback_and_preserves_retry_identity(store, monkeypatch):
    _stub_pools(monkeypatch, store)
    client = FakeClient()
    c, _ = _app(store, client, monkeypatch)
    rid = _recipe(store)
    c.post(f"/road_trip/recipes/{rid}/build")
    revision = store.road_trip.get_road_trip_draft(rid)['revision']
    response = c.post(f"/road_trip/draft/{rid}/save", data={'draft_revision': revision})
    assert response.status_code == 200 and "Couldn't save" not in response.text
    saved = store.road_trip.get_road_trip_recipe(rid)['last_playlist_id']
    pid = int(saved.split(':')[1])
    assert f'window.tcPlayPlaylist({pid})' in response.text
    assert client.created == [] and client.added == []
    response = c.post(f"/road_trip/draft/{rid}/save", data={'draft_revision': revision})
    assert response.status_code == 200 and "Couldn't save" not in response.text
    assert store.road_trip.get_road_trip_recipe(rid)['last_playlist_id'] == saved
    assert len(store.playlists.get_playlists()) == 1


@pytest.mark.parametrize("failure", ["save", "missing"])
def test_save_failures_use_the_standard_feedback_and_leave_no_saved_link(native_sql_calls, store, monkeypatch, failure):
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store)
    c.post(f"/road_trip/recipes/{rid}/build")
    draft_before = store.road_trip.get_road_trip_draft(rid)
    if failure == "save":
        def failed(*args, **kwargs):
            raise RuntimeError("private provider details")
        monkeypatch.setattr(recording_playlists, "save_generated", failed)
    else:
        store.road_trip.delete_road_trip_draft(rid)

    response = c.post(f"/road_trip/draft/{rid}/save", data={"launch_id": "road-trip-failure"})

    assert response.status_code == 200
    assert "Couldn't save" in response.text
    completion = re.search(r'\bgenComplete\((.*?)\);', response.text, re.S)
    assert completion is not None
    assert json.loads('[' + completion.group(1) + ']') == [
        'road-trip-failure', False]
    assert "private provider details" not in response.text
    assert "window.location.assign" not in response.text
    assert store.road_trip.get_road_trip_recipe(rid)["last_playlist_id"] is None
    if failure != 'missing':
        draft_after = store.road_trip.get_road_trip_draft(rid)
        assert draft_after['picks'] == draft_before['picks']
        assert not draft_after.get('saved_playlist_id')


def test_draft_survives_a_reload_and_is_discardable(native_sql_calls, store, monkeypatch):
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    rid = _recipe(store)
    c.post(f"/road_trip/recipes/{rid}/build")

    initial = c.get("/road_trip").text
    assert "Save playlist" in initial
    assert "Discard this playlist?" not in initial

    c.request("DELETE", f"/road_trip/draft/{rid}")

    assert store.road_trip.get_road_trip_draft(rid) is None
    assert "Save playlist" not in c.get("/road_trip").text


def test_draft_endpoints_recover_when_the_draft_is_gone(store):
    c, _ = _app(store)
    rid = _recipe(store)
    r = c.post(f"/road_trip/draft/{rid}/shuffle")
    assert r.status_code == 200
    assert "build it again" in r.text


def test_autocomplete_artists(store):
    client = FakeClient(search_results=[
        {"artist": "Tame Impala", "browseId": "UC1"}, {"artist": "Tame Impala", "browseId": "UC1"}])
    c, _ = _app(store, client)
    r = c.get("/road_trip/autocomplete/artists?q=Tame")
    assert r.status_code == 200
    assert r.json()["results"] == [{'key': '@youtube-artist:UC1:Tame Impala', 'name': 'Tame Impala'}]
    assert store.artists.provider_identity('UC1') is None


@pytest.mark.parametrize('selected_known', [True, False], ids=['both-known', 'second-channel-new'])
def test_same_name_passenger_edit_preserves_exact_artist_through_build(store, monkeypatch, selected_known):
    channels = ['UCLeftArtist', 'UCRightArtist']
    left_artist = store.artists.ensure_artist('Twins', provider='youtube', provider_id=channels[0])
    right_artist = (store.artists.ensure_artist('Twins', provider='youtube', provider_id=channels[1])
                    if selected_known else None)

    class Provider(FakeClient):
        def __init__(self):
            super().__init__()
            self.requested = []

        def search(self, query, filter='songs'):
            assert filter == 'artists'
            return [{'artist': 'Twins', 'browseId': channel} for channel in channels]

        def get_artist(self, channel):
            self.requested.append(channel)
            other = next(artist for artist in channels if artist != channel)
            return {'songs': {'results': [
                {'videoId': f'wrong-{other}', 'title': 'Same-name artist',
                 'artists': [{'name': 'Twins', 'id': other}], 'duration_seconds': 300},
                {'videoId': f'guest-{channel}', 'title': f'Song {channel}',
                 'artists': [{'name': 'Collaborator', 'id': 'UCCollaborator'},
                             {'name': 'Twins', 'id': channel}], 'duration_seconds': 300},
            ]}}

    monkeypatch.setattr(candidates, '_facts', lambda *args: {'duration': 300, 'year': 2000})
    provider = Provider()
    client, _ = _app(store, provider, monkeypatch)
    suggestions = client.get('/road_trip/autocomplete/artists?q=Twins').json()['results']
    assert [(item['name'], item['channel']) for item in suggestions] == [('Twins', channel) for channel in channels]
    assert suggestions[0]['key'] == f'@artist:{left_artist}'
    assert store.artists.provider_identity(channels[1]) == right_artist
    fields = {'name': 'Passenger Twins', 'own_pct': 0, 'target_minutes': 15}
    saved = client.post('/road_trip/recipes', data={**fields, 'artists': json.dumps([suggestions[1]['key']])})
    assert saved.status_code == 200
    recipe_id = _editor_recipe_id(saved.text)
    right_artist = store.artists.provider_identity(channels[1])
    assert right_artist and right_artist != left_artist
    selected_key = f'@artist:{right_artist}'
    reloaded = client.post(f'/road_trip/recipes/{recipe_id}/edit')
    assert reloaded.status_code == 200 and selected_key in reloaded.text
    assert store.road_trip.get_road_trip_recipe(recipe_id)['artist_refs'] == {
        selected_key: {'name': 'Twins', 'browse_id': channels[1]},
    }
    assert client.post(f'/road_trip/recipes/{recipe_id}/build').status_code == 200
    assert provider.requested == [channels[1]]
    state = store.road_trip.get_road_trip_draft(recipe_id)
    assert state['picks'] == [f'guest-{channels[1]}']
    assert state['inputs']['artists'] == [selected_key]

    updated = client.post('/road_trip/recipes', data={**fields, 'id': recipe_id,
                          'artists': json.dumps([suggestions[0]['key']])})
    assert updated.status_code == 200
    assert provider.requested == channels[::-1]
    state = store.road_trip.get_road_trip_draft(recipe_id)
    assert [row['video_id'] for row in state['pool']] == [f'guest-{channels[0]}']
    assert state['picks'] == [f'guest-{channels[0]}']


@pytest.mark.parametrize('action', ['slot/0', 'shuffle'])
@pytest.mark.parametrize('resolved', [True, False], ids=['saved-artist-id', 'name-only'])
def test_draft_without_artist_refs_uses_its_saved_recipe(store, monkeypatch, action, resolved):
    client, _ = _app(store, monkeypatch=monkeypatch)
    vectors = []
    for video, artist, channel, vector in (
        ('left-seed', 'Twins', 'UCLeftArtist', [0, 1]),
        ('right-seed', 'Twins', 'UCRightArtist', [1, 0]),
        ('left-fit', 'First Artist', 'UCFirst', [0, 1]),
        ('right-fit', 'Second Artist', 'UCSecond', [1, 0]),
    ):
        store.tracks.upsert_track(video, video, artist, duration_s=300,
                                  credits=[{'name': artist, 'id': channel}])
        key = store.tracks.identity_key_for_video(video)
        vectors.append((key, np.array(vector, dtype=np.float32).tobytes()))
    store.rec_model.replace_rec_content_vectors(vectors)

    artist_id = store.artists.ensure_artist('Twins', provider='youtube', provider_id='UCRightArtist')
    selected = f'@artist:{artist_id}' if resolved else 'Twins'
    recipe_id = store.road_trip.save_road_trip_recipe(None, 'Trip', 100, [selected], [], 15, 1000)
    assert client.post(f'/road_trip/recipes/{recipe_id}/build').status_code == 200
    draft = store.road_trip.get_road_trip_draft(recipe_id)
    assert draft['picks'] and not draft['building']
    draft['inputs'] = {'artists': ['Twins'], 'genres': []}
    store.road_trip.save_road_trip_draft(recipe_id, draft, 1000)

    fits = []
    rank = RoadTripFacts.ranking

    def observe_ranking(facts, state, own, now):
        result = rank(facts, state, own, now)
        fits.append((result.passenger_fit['right-fit'], result.passenger_fit['left-fit']))
        return result

    monkeypatch.setattr(RoadTripFacts, 'ranking', observe_ranking)
    assert client.post(f'/road_trip/draft/{recipe_id}/{action}').status_code == 200
    saved = store.road_trip.get_road_trip_draft(recipe_id)
    assert saved['inputs']['artists'] == [selected]
    if action == 'slot/0':
        assert saved['banned'] == [draft['picks'][0]]
    assert fits == [(1., 0. if resolved else 1.)]


def test_artist_genre_lookup_feeds_the_form(store, monkeypatch):
    """Adding an artist pre-fills their genre, so the mix reaches past that one artist."""
    monkeypatch.setattr(candidates, "artist_genre",
                        lambda s, name: "Alternative Rock" if name == "Weezer" else None)
    c, _ = _app(store)

    assert c.get("/road_trip/artist_genre?name=Weezer").json() == {"genre": "Alternative Rock"}
    assert c.get("/road_trip/artist_genre?name=Nobody").json() == {"genre": ""}
    assert c.get("/road_trip/artist_genre?name=").json() == {"genre": ""}   # no key, no lookup


def test_autocomplete_artists_empty_query(store):
    c, _ = _app(store)
    assert c.get("/road_trip/autocomplete/artists?q=").json()["results"] == []


def test_road_trip_page_shows_saved_recipe_and_last_playlist_link(store):
    store.road_trip.save_road_trip_recipe(None, "Beach Run", 60, ["Tame Impala"], ["synthpop"], 240, 1000.0)
    rid = store.road_trip.list_road_trip_recipes()[0]["id"]
    store.road_trip.set_road_trip_last_playlist(rid, "PL_ABC")

    c, _ = _app(store)
    html = c.get("/road_trip").text

    assert "Beach Run" in html
    assert "Tame Impala" in html
    assert "Synth-Pop" in html
    assert "60% yours · 40% theirs · 4h" in html
    assert "PL_ABC" in html             # last-saved playlist link present


def test_save_and_build_in_one_step_and_cleaned_draft_layout(store, monkeypatch):
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)

    r = c.post("/road_trip/recipes", data={
        "name": "One Step Trip", "own_pct": "60", "familiarity_pct": "50",
        "target_minutes": "30", "artists": json.dumps(["Tame Impala"]),
        "genres": json.dumps(["synthpop"]), "blacklist_genres": "[]", "build": "1",
    })

    assert r.status_code == 200
    recipes = store.road_trip.list_road_trip_recipes()
    assert len(recipes) == 1
    rid = recipes[0]["id"]
    assert store.road_trip.get_road_trip_draft(rid) is not None
    assert f'hx-post="/road_trip/recipes/{rid}/build"' in r.text
    assert "Rebuild" in r.text
    assert "Percentages set the share of songs." not in r.text
    assert "Swap anything you don't want" not in r.text
    passenger_section = r.text.split("<strong>Passenger music</strong>")[1].split("<strong>Your music</strong>")[0]
    assert "Passenger years" in passenger_section
    assert "Passenger years" not in r.text.split("<strong>Your music</strong>")[1]


def test_autocomplete_artists_includes_thumbnails_for_unique_and_duplicate_names(store):
    client = FakeClient(search_results=[
        {"artist": "Sasha", "browseId": "UCSasha",
         "thumbnails": [{"url": "https://img.example/sasha.jpg", "width": 120, "height": 120}]},
    ])
    c, _ = _app(store, client)
    r = c.get("/road_trip/autocomplete/artists?q=Sasha")
    assert r.status_code == 200
    assert r.json()["results"] == [{
        "key": "@youtube-artist:UCSasha:Sasha",
        "name": "Sasha",
        "thumbnail": "https://img.example/sasha.jpg",
    }]


def test_artist_genre_falls_back_to_lastfm_for_unowned_youtube_or_untagged_artist(store, monkeypatch):
    candidates._ARTIST_GENRE_CACHE.clear()
    try:
        untagged_id = store.artists.ensure_artist("Sasha", provider="youtube", provider_id="UCTaggedNone")
        tagged_id = store.artists.ensure_artist("Tagged Artist", provider="youtube", provider_id="UCTaggedLocal")
        entry = store.tracks.upsert_track("v-tagged", "Local Song", "Tagged Artist", "Album", 200, 1,
                                          artist_browse_id="UCTaggedLocal")
        store.tracks.set_track_genre(entry, "Ambient")
        calls = []
        monkeypatch.setattr(candidates.lastfm, "api_key", lambda s: "lastfm-key")
        monkeypatch.setattr(candidates.lastfm, "artist_genre",
                            lambda artist, key, matcher=None: calls.append(artist) or (
                                "Electronic" if artist == "Sasha" else None))

        assert candidates.artist_genre(store, "@youtube-artist:UCNewSasha:Sasha") == "Electronic"
        assert candidates.artist_genre(store, f"@artist:{untagged_id}") == "Electronic"
        assert candidates.artist_genre(store, f"@artist:{tagged_id}") == "Ambient"
        assert calls == ["Sasha"]
    finally:
        candidates._ARTIST_GENRE_CACHE.clear()


def test_passenger_artist_balance_tilt_unpin_and_load_normalization(store, monkeypatch):
    _stub_pools(monkeypatch, store)
    c, _ = _app(store, monkeypatch=monkeypatch)
    sasha_id = store.artists.ensure_artist("Sasha", provider="youtube", provider_id="UCSasha")
    digweed_id = store.artists.ensure_artist("John Digweed", provider="youtube", provider_id="UCDigweed")
    sasha_key, digweed_key = f"@artist:{sasha_id}", f"@artist:{digweed_id}"
    rid = store.road_trip.save_road_trip_recipe(
        None, "Balanced Duo", 0, [sasha_key, digweed_key], ["Electronic", "Dance"], 20, 1000)
    recipe = store.road_trip.get_road_trip_recipe(rid)
    state = road_trip_rec.start_draft(store, recipe, 1000, seed=5)
    pool = []
    for i in range(6):
        s_row = candidates._candidate(f"s-{i}", f"Sasha {i}", "Sasha", "", None, 300, "theirs", "Electronic", 1998)
        s_row.update(artist_browse_id="UCSasha", artist_ids=[sasha_id], input=sasha_key, score=1.0)
        d_row = candidates._candidate(f"d-{i}", f"Digweed {i}", "John Digweed", "", None, 300, "theirs", "Dance", 2001)
        d_row.update(artist_browse_id="UCDigweed", artist_ids=[digweed_id], input=digweed_key, score=1.0)
        pool.extend((s_row, d_row))
    state["pool"] = pool
    state["done_inputs"] = [sasha_key, digweed_key]
    state["own_facts_left"] = 0
    road_trip_rec.finish_draft(state, store, 1000)
    # Simulate an older saved draft missing artist axes: GET /road_trip normalizes it on load.
    state["axes"]["theirs"] = [a for a in state["axes"]["theirs"] if a["kind"] != "artist"]
    state["revision"] = uuid4().hex
    store.road_trip.save_road_trip_draft(rid, state, 1000)

    html = c.get("/road_trip").text
    assert 'aria-label="Sasha"' in html and 'aria-label="John Digweed"' in html
    normalized = store.road_trip.get_road_trip_draft(rid)
    artist_axes = {a["name"]: a["balance_pct"] for a in normalized["axes"]["theirs"] if a["kind"] == "artist"}
    assert artist_axes == {"Sasha": 50, "John Digweed": 50}

    tilted = c.post(f"/road_trip/draft/{rid}/tilt",
                    data={"party": "theirs", "axis": f"artist:{sasha_key}", "share": "100"})
    assert tilted.status_code == 200
    after_tilt = store.road_trip.get_road_trip_draft(rid)
    assert not after_tilt["pending"]
    assert after_tilt["targets"]["theirs"][f"artist:{sasha_key}"] == 1.0
    assert f"artist:{digweed_key}" not in after_tilt["targets"]["theirs"]
    tilted_axes = {a["name"]: a["balance_pct"] for a in after_tilt["axes"]["theirs"] if a["kind"] == "artist"}
    assert tilted_axes == {"Sasha": 100, "John Digweed": 50}
    sasha_count = sum(1 for r in after_tilt["picked"] if r["artist"] == "Sasha")
    digweed_count = sum(1 for r in after_tilt["picked"] if r["artist"] == "John Digweed")
    assert sasha_count > digweed_count > 0

    zeroed = c.post(f"/road_trip/draft/{rid}/tilt",
                    data={"party": "theirs", "axis": f"artist:{digweed_key}", "share": "0"})
    assert zeroed.status_code == 200
    after_zero = store.road_trip.get_road_trip_draft(rid)
    assert all(r["artist"] == "Sasha" for r in after_zero["picked"])
    assert after_zero["targets"]["theirs"][f"artist:{sasha_key}"] == 1.0
    assert after_zero["targets"]["theirs"][f"artist:{digweed_key}"] == 0.0

    # Keep a genre pin alongside the artist pin to ensure unpinning artists leaves genre pins untouched.
    c.post(f"/road_trip/draft/{rid}/tilt", data={"party": "theirs", "axis": "genre:Electronic", "share": "50"})
    unpinned = c.post(f"/road_trip/draft/{rid}/unpin", data={"party": "theirs", "axis": f"artist:{sasha_key}"})
    assert unpinned.status_code == 200
    after_unpin = store.road_trip.get_road_trip_draft(rid)
    assert f"artist:{sasha_key}" not in after_unpin["targets"]["theirs"]
    assert f"artist:{digweed_key}" not in after_unpin["targets"]["theirs"]
    assert after_unpin["targets"]["theirs"]["genre:Electronic"] == 0.5


def test_road_trip_nav_link_present(store):
    c, _ = _app(store)
    html = c.get("/road_trip").text
    assert 'href="/road_trip"' in html


def test_save_recipe_preserves_include_and_broad_same_genre_and_dedupes_within_role(store):
    c, _ = _app(store)
    digweed_id = store.artists.ensure_artist("John Digweed", provider="youtube", provider_id="UCDigweed")

    # Separate include ("Electronic like John Digweed") and broad ("Electronic") selections stay valid.
    res = c.post("/road_trip/recipes", data={
        "name": "Digweed Route",
        "artists": json.dumps([f"@artist:{digweed_id}"]),
        "genres": json.dumps(["Electronic"]),
        "broad_genres": json.dumps(["Electronic"]),
        "blacklist_genres": json.dumps(["Metal", "metal"]),
        "target_minutes": "45",
    })
    assert res.status_code == 200
    recipes = store.road_trip.list_road_trip_recipes()
    assert len(recipes) == 1
    assert recipes[0]["genres"] == ["Electronic"]
    assert recipes[0]["broad_genres"] == ["Electronic"]
    assert recipes[0]["blacklist_genres"] == ["Metal"]

    # Duplicate/alias genres submitted within the same role are deduplicated instead of raising HTTP 500.
    deduped = c.post("/road_trip/recipes", data={
        "id": str(recipes[0]["id"]),
        "name": "Digweed Route",
        "artists": json.dumps([f"@artist:{digweed_id}"]),
        "genres": json.dumps(["Synth-Pop", "synthpop", "Rock", "rock"]),
        "broad_genres": json.dumps(["Electronic", "electronic"]),
        "blacklist_genres": "[]",
        "target_minutes": "45",
    })
    assert deduped.status_code == 200
    updated = store.road_trip.get_road_trip_recipe(recipes[0]["id"])
    assert updated["genres"] == ["Synth-Pop", "Rock"]
    assert updated["broad_genres"] == ["Electronic"]

    # Remaining contract errors (such as selecting the same artist twice) render cleanly without HTTP 500.
    bad = c.post("/road_trip/recipes", data={
        "name": "Bad Artist Route",
        "artists": json.dumps([f"@artist:{digweed_id}", f"@artist:{digweed_id}"]),
        "genres": "[]",
        "broad_genres": "[]",
        "blacklist_genres": "[]",
        "target_minutes": "45",
    })
    assert bad.status_code == 200
    assert "rt-error" in bad.text and "same artist twice" in bad.text
