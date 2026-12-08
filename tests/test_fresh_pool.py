import re
import logging
from contextlib import closing, contextmanager
from tests.enrichment_support import seed_discovered_enrichment
import threading
import time
from types import SimpleNamespace

import pytest

from tests.test_home_other_genres import seed_genres
from tests.test_mode_cards_route import _client as current_client
from tests.home_fixture_support import (
    home_control_routes, home_routes_only, prepared_client as _prepared_client, returning_listener,
)
from tests.home_fixture_support import publish_cards, without_metadata_providers
from tests.recommendation_support import publish_bundles, seed_bundle_subjects, seed_library_favorites, seed_publication_subjects
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, file_consumer_store as store, mock_snapshot_coordinator, native_sql_calls,
    reuse_reporting_reader, without_query_timing,
)
from yt_playlist.core.activity import Activity
from yt_playlist.rec import embedding_vectors as embed, fresh_pool, road_trip_candidates, surfaces, mode_inputs as mode_surfaces
from yt_playlist.composition import pool_composition, mode_composition
from yt_playlist.rec import mode_inputs


def stub_acquisition(monkeypatch, populate):
    def compose(store):
        return SimpleNamespace(populate=lambda client, now, include, avoid, progress:
            populate(store, client, now, include_genres=include, avoid_genres=avoid, on_progress=progress))
    monkeypatch.setattr(pool_composition, 'fresh', compose)
from yt_playlist.util.matching import identity_key


pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')


@pytest.fixture(autouse=True)
def fresh_routes(monkeypatch, home_control_routes,
                 without_metadata_providers, fresh_template_bytecode):
    from yt_playlist.rec import home_cards
    from yt_playlist.web import app as webapp

    # Fresh selection, jobs and publication stay real. Audit history has its
    # own contract checks and is independent of these discovery workflows.
    monkeypatch.setattr(home_cards.HomeCards, 'audit', lambda *args, **kwargs: None)
    templates = webapp.Jinja2Templates

    def compiled_templates(*args, **kwargs):
        result = templates(*args, **kwargs)
        result.env.bytecode_cache = fresh_template_bytecode
        return result

    monkeypatch.setattr(webapp, 'Jinja2Templates', compiled_templates)


def _client(store, now=1000.0):
    returning_listener(store, 'mixes', now=now)
    return current_client(store, now)


def prepared_client(store):
    # The requested Fresh worker/preparation runs explicitly in these tests.
    # Unrelated periodic learning would replace synthetic prior-listening usage.
    return _prepared_client(store, background_work=False, backend_options={'use_uvloop': True})


def test_fresh_card_waits_for_metadata_then_renders_discoveries(metadata_store):
    store = metadata_store
    tracks = [{'key': identity_key(f'Unenriched {i}', f'Unknown artist {i}'),
               'title': f'Unenriched {i}', 'artist': f'Unknown artist {i}', 'video_id': f'new{i}'}
              for i in range(12)]
    keys = [track['key'] for track in tracks]
    # Catalog ingestion is below the metadata gate. Preserve all twelve raw,
    # unenriched discoveries without repeating delivery and artist inference.
    seed_publication_subjects(store, tracks, discoveries=keys, now=100)
    mode_composition.prepare_bundles(store, 200)

    with _client(store) as client:
        waiting = client.get("/home/cards")
        assert waiting.status_code == 200
        assert '"title": "Unenriched ' not in waiting.text
        assert "Discover a fresh mix" in waiting.text

        for key in keys:
            seed_discovered_enrichment(store, key, "House", None)
        pool_composition.prepare_fresh(store, 250)
        response = client.get("/home/cards")
    assert response.status_code == 200
    assert '"title": "Unenriched ' in response.text
    assert 'hx-post="/home/generate"' in response.text
    assert "Discover a fresh mix" not in response.text


def test_populate_searches_each_selected_genre_and_keeps_only_new_matching_songs(store, monkeypatch):
    genres = ["house", "dnb", "pop"]
    monkeypatch.setattr(fresh_pool.home_themes, "genre_options", lambda s: [
        {"family": "house", "label": "house"}, {"family": "dnb", "label": "drum & bass"},
        {"family": "pop", "label": "pop"}])
    requested = []
    def artists(store, genre, limit):
        requested.append(genre)
        return [f"{genre} artist"]
    def songs(client, kind, artist, cap, store):
        assert kind == "artist"
        return [dict(video_id=artist, title="New song", artist=artist, genre=""),
                dict(video_id="owned", title="Owned", artist="Owned artist", genre="House"),
                dict(video_id="wrong", title="Wrong", artist="Other", genre="Classical")], []
    store.tracks.upsert_track("owned", "Owned", "Owned artist", None, None)
    monkeypatch.setattr(road_trip_candidates, "genre_artists", artists)
    monkeypatch.setattr(road_trip_candidates, "other_input_songs", songs)
    encoded = []
    monkeypatch.setattr(embed, "build_discovered_content_vectors", lambda s: encoded.append(s))
    messages = []
    client = object()

    def unexpected_full_read(*args):
        raise AssertionError('Population must read membership without hydrating discovery tracks')
    with monkeypatch.context() as patch:
        patch.setattr(type(store.discovery), 'get_discovered_tracks', unexpected_full_read)
        assert pool_composition.populate_fresh(store, client, 1000, genres, on_progress=messages.append) == 3
    assert requested == ["drum & bass", "house", "pop"]
    rows = store.discovery.get_discovered_tracks()
    assert len(rows) == 3
    # The search family is provenance, not verified genre metadata for the song.
    assert all(row['genre'] is None for row in rows)
    assert all(r["source_browse_id"].startswith("genre:") for r in rows)
    assert encoded == [store] and messages
    # A repeat does not erase metadata already enriched on a discovered song.
    seed_discovered_enrichment(store, rows[0]["identity_key"], "House", "2020")
    with monkeypatch.context() as patch:
        patch.setattr(type(store.discovery), 'get_discovered_tracks', unexpected_full_read)
        assert pool_composition.populate_fresh(store, client, 1000, genres) == 0
    assert store.discovery.discovered_tracks_by_keys([rows[0]["identity_key"]])[rows[0]["identity_key"]]["year"] == "2020"
    store.discovery.prune_orphan_discovered_tracks()
    assert len(store.discovery.get_discovered_tracks()) == 3


def test_populate_respects_genres_to_avoid(store, monkeypatch):
    # Population consumes genre choices, not prepared model/candidate pools.
    monkeypatch.setattr(fresh_pool.home_themes, 'genre_options', lambda s: [
        {'family': genre, 'label': genre} for genre in ('jazz', 'techno', 'house', 'dnb')])
    requested = []
    monkeypatch.setattr(road_trip_candidates, "genre_artists", lambda s, genre, limit: requested.append(genre) or [])
    monkeypatch.setattr(embed, "build_discovered_content_vectors", lambda s: None)
    pool_composition.populate_fresh(store, object(), 1000, avoid_genres=["jazz", "techno"])
    assert set(requested) == {'house', 'dnb'}


def test_selected_fresh_mix_balances_all_three_genres_and_requires_missing_families(store):
    from collections import Counter
    from yt_playlist.util import genre_map

    tracks = [surfaces.ForYouItem(f"Song {genre} {i}", f"Artist {genre} {i}", "", f"{genre}{i}",
                                None, 0, "", key=f"{genre}{i}|artist{i}", genre=genre)
              for genre in ("House", "Drum & Bass", "Pop") for i in range(20)]
    bundle = {"all": {"fresh": [surfaces._item_to_fresh_dict(t) for t in tracks]}}
    seed_bundle_subjects(store, bundle)
    for track in tracks:
        seed_discovered_enrichment(store, track.key, track.genre, None)
    publish_bundles(store, bundle, 1)
    chosen = fresh_pool.pick(store, 1000, ["house", "dnb", "pop"])
    assert Counter(genre_map.family(t["genre"]) for t in chosen) == {"house": 4, "dnb": 4, "pop": 4}
    tracks[:] = [t for t in tracks if t.genre == "House"]
    publish_bundles(store, {"all": {"fresh": [surfaces._item_to_fresh_dict(t) for t in tracks]}}, 2)
    assert fresh_pool.pick(store, 1000, ["house", "dnb", "pop"]) == []


def _without_fresh(store):
    # These workflows need selected Jazz/Techno offers and an empty Fresh slot.
    # Publish that state once, without seeding hundreds of unrelated subjects.
    seed_genres(store, genres=['Jazz','Techno'], tracks_per_lane=8, fresh=False)


@pytest.fixture
def prepared_fresh_home(store, fresh_home_template):
    fresh_home_template.restore(store)


def _job_id(response):
    return re.search(r'hx-get="/home/fresh-pool/(\d+)"', response.text)[1]


@pytest.fixture(scope='module')
def fresh_workflow_schema():
    with bounded_consumer_schema((('house', 'House'), ('jazz', 'Jazz'), ('techno', 'Techno'))) as schema:
        yield schema


@pytest.fixture
def metadata_store(tmp_path, monkeypatch):
    """Real Fresh SQL/files with the House metadata consumed by this workflow."""
    from yt_playlist.rec import home_prepared

    # Independent Discover/Revisit summaries are not inputs to Fresh's mix
    # eligibility. Their producers have separate preparation tests.
    monkeypatch.setattr(home_prepared, 'prepare_discovery', lambda *args: None)
    monkeypatch.setattr(home_prepared, 'prepare_revisit', lambda *args: None)
    # Metadata eligibility has no competing source writer. Keep both real
    # ranking/publication rounds while supplying uncontended coordination.
    with bounded_consumer_schema((('house', 'House'),), snapshot_guards=False) as schema:
        with _file_consumer_store(tmp_path, schema, snapshot_guards=False) as database:
            with mock_snapshot_coordinator(database, monkeypatch):
                yield database


@pytest.fixture(scope='module')
def fresh_template_bytecode(tmp_path_factory):
    from jinja2 import FileSystemBytecodeCache

    return FileSystemBytecodeCache(str(tmp_path_factory.mktemp('fresh-template-bytecode')))


@pytest.fixture
def fresh_workflow_home(fresh_workflow_schema, fresh_template_bytecode,
                        without_metadata_providers, monkeypatch, tmp_path):
    from yt_playlist.web import app as webapp

    monkeypatch.setattr(webapp, 'preload_home_templates', lambda env: None)
    with _file_consumer_store(tmp_path, fresh_workflow_schema) as store, reuse_reporting_reader(store, monkeypatch):
        with _fresh_workflow_client(store, fresh_template_bytecode) as client:
            yield store, client


@pytest.fixture
def empty_search_home(tmp_path, monkeypatch, fresh_template_bytecode, without_metadata_providers):
    # Empty-search retry owns job settlement and real candidate publication,
    # independently of conflict detection against another source writer.
    with bounded_consumer_schema((('house', 'House'), ('jazz', 'Jazz'), ('techno', 'Techno')),
                                 snapshot_guards=False) as schema:
        with _file_consumer_store(tmp_path, schema, snapshot_guards=False) as store:
            with mock_snapshot_coordinator(store, monkeypatch):
                with _fresh_workflow_client(store, fresh_template_bytecode) as client:
                    yield store, client


@contextmanager
def _fresh_workflow_client(store, bytecode):
    _fresh_workflow_menu(store)
    client = prepared_client(store)
    client.app.state.ctx.templates.env.bytecode_cache = bytecode
    with client:
        yield client


def _fresh_workflow_menu(store):
    from yt_playlist.rec import home_cards, taste_analysis

    # Publish usable library pools with room for a Fresh discovery card.
    returning_listener(store, 'mixes', now=1000)
    pools = {}
    for lane in ('wheelhouse', 'explore', 'comfort'):
        pools[lane] = []
        for genre in ('Jazz', 'Techno'):
            for index in range(4):
                video = f'prepared-{lane}-{genre.lower()}-{index}'
                title, artist = f'Prepared {lane} {genre} {index}', f'{genre} artist {index}'
                pools[lane].append({'key': identity_key(title, artist), 'title': title,
                                    'artist': artist, 'video_id': video, 'genre': genre})
    seed_publication_subjects(store, [track for pool in pools.values() for track in pool])
    seed_library_favorites(store, pools['comfort'])
    publish_bundles(store, {'all': pools, '_meta': {'unmodeled': True, 'full_pools': True}}, now=1000)
    summary = taste_analysis.prepare_library_summary(store, 1000)
    assert {option['family'] for option in summary['genre_options']} == {'jazz', 'techno'}
    # The Fresh request owns selection. Supply completed ordinary cards from
    # the published pools so fixture setup does not run a separate selection.
    protos = [home_cards._proto(store, lane, lane.title(), tracks, 1000) for lane, tracks in pools.items()]
    for proto in protos:
        proto['recipe'] = {'lane': proto['lane']}
    result = home_cards.CardsResult(protos, [{'proto': proto, 'pool': None} for proto in protos],
                                    None, None, summary['genre_options'], [], 0, None)
    publish_cards(store, result, 1000)


def test_fresh_slot_starts_once_rejoins_on_refresh_and_becomes_a_scoped_mix(fresh_workflow_home, monkeypatch):
    store, client = fresh_workflow_home
    started, release = threading.Event(), threading.Event()
    calls = []
    def populate(store, client, now, **params):
        calls.append(params)
        params["on_progress"]("Finding fresh jazz songs…")
        started.set()
        release.wait()
    stub_acquisition(monkeypatch, populate)
    tracks, rankings = [], []
    monkeypatch.setattr(surfaces, "cold_candidates", lambda *a, **k: rankings.append(True) or tracks)
    preview = client.post("/home/mix-genres", data={"genres": ["jazz", "techno"]})
    assert 'class="fresh-pool-art"' in preview.text
    assert not calls  # merely rendering the slot does not start discovery
    assert not rankings  # it must not score thousands of existing discoveries either
    try:
        response = client.post("/home/fresh-pool", data={"include_genres": ["jazz", "techno"]})
        assert started.wait(1)
        job_id = _job_id(response)
        job = client.app.state.ctx.jobs.get(int(job_id))
        assert not job.done
        assert f'/home/fresh-pool/{job_id}' in client.get("/home/cards").text
        second = client.post("/home/fresh-pool", data={"include_genres": ["jazz", "techno"]})
        assert _job_id(second) == job_id and len(calls) == 1
        assert not job.done
        assert calls[0]["include_genres"] == ["jazz", "techno"]
        assert 'aria-busy="true"' in response.text
        assert 'hx-trigger="every 2s"' in response.text
        assert 'hx-post="/home/generate"' not in response.text
        assert not rankings  # polling and refreshing a running job must stay cheap
        # The clicked job prepares the new cold pool without waiting for a periodic mode rebuild.
        tracks.extend(surfaces.ForYouItem(f"New {i}", f"Artist {i}", "", f"new{i}", None, 0, "",
                                        key=identity_key(f"New {i}", f"Artist {i}"),
                                        genre="Jazz" if i % 2 else "Techno")
                      for i in range(12))
        subjects = [dict(key=track.key, video_id=track.video_id, title=track.title,
                         artist=track.artist, genre=track.genre) for track in tracks]
        seed_publication_subjects(store, subjects, discoveries=[track.key for track in tracks], now=1000)
        for track in tracks:
            seed_discovered_enrichment(store, track.key, track.genre, None)
    finally:
        release.set()
    # This waits for the worker's real typed publication, not a page request.
    # Polling stays responsive while the background preparation is unfinished.
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        ready = client.get(f"/home/fresh-pool/{job_id}")
        if 'hx-trigger="every 2s"' not in ready.text:
            break
        time.sleep(.01)
    assert '"title": "New ' in ready.text
    assert 'hx-post="/home/generate"' in ready.text
    assert '"include": ["jazz", "techno"]' in ready.text
    assert '"model": "fresh"' in ready.text
    assert 'hx-trigger="every 2s"' not in ready.text
    assert '"title": "New ' in client.get("/home/cards").text
    # Stored discoveries work with a new job registry too, without rebuilding cached modes.
    with closing(prepared_client(store)) as reopened:
        assert '"title": "New ' in reopened.get("/home/cards").text
    assert rankings == [True]  # ready cards reuse the persisted ranking across renders/restarts


@pytest.mark.parametrize('deferred', [False, True])
def test_fresh_workflow_job_starts_once_and_rejoins_until_publication(monkeypatch, deferred):
    from unittest.mock import Mock
    from yt_playlist.web.jobs import SyncJobs, start_fresh_pool

    started, release = threading.Event(), threading.Event()
    ctx = SimpleNamespace(work=Activity(), jobs=SyncJobs(), now_fn=lambda: 1000,
        store=SimpleNamespace(recommendations=SimpleNamespace(head=Mock(return_value={'id': 17}))),
        client_provider=lambda: {1: object()},
        rec_worker=SimpleNamespace(trigger_candidate_refresh=Mock(), trigger_home_refresh=Mock()),
        logger=logging.getLogger(__name__))
    parameters = {'include_genres': ['jazz', 'techno'], 'avoid_genres': []}
    calls = []

    def populate(store, client, now, **kwargs):
        assert store is ctx.store and threading.current_thread() is not threading.main_thread()
        calls.append({key: value for key, value in kwargs.items() if key != 'on_progress'})
        kwargs['on_progress']('Finding fresh jazz songs…')
        started.set()
        assert release.wait(2)

    stub_acquisition(monkeypatch, populate)
    prepare = Mock(return_value=None if deferred else {})
    monkeypatch.setattr(mode_composition, 'scheduled', prepare)
    job = start_fresh_pool(ctx, parameters)
    try:
        assert started.wait(1) and not job.done
        assert start_fresh_pool(ctx, parameters) is job
        assert calls == [parameters] and not prepare.called
        assert job.events[-1]['text'] == 'Finding fresh jazz songs…'
    finally:
        release.set()
        assert ctx.work.wait(2)
    prepare.assert_called_once_with(ctx.store, 1000)
    assert job.result == {'generation': 17, 'requested_at': 1000}
    assert job.done is not deferred and job.error is None
    ctx.rec_worker.trigger_home_refresh.assert_not_called()
    if deferred:
        assert job.outcome == 'waiting'
        ctx.rec_worker.trigger_candidate_refresh.assert_not_called()
        assert start_fresh_pool(ctx, parameters) is job and len(calls) == 1
    else:
        ctx.rec_worker.trigger_candidate_refresh.assert_not_called()


def test_loading_and_choosing_genres_do_not_discover_or_rank_a_fresh_pool(fresh_workflow_home, monkeypatch):
    from yt_playlist.rec import choice_evidence

    store, client = fresh_workflow_home
    calls = []
    monkeypatch.setattr(surfaces, "cold_candidates", lambda *a, **k: calls.append("rank") or [])
    stub_acquisition(monkeypatch, lambda *a, **k: calls.append("discover"))
    # Visible-choice capture has separate persistence owners. This contract
    # observes whether these ordinary controls trigger discovery or ranking.
    monkeypatch.setattr(choice_evidence, 'present', lambda *args, **kwargs: None)
    for response in [client.get("/home/cards"),
                     client.post("/home/mix-genres", data={"genres": ["jazz", "techno"]}),
                     client.get("/home/cards"),
                     client.post("/home/breadth", data={"breadth_bias": "0.5"})]:
        assert response.status_code == 200
        assert 'class="fresh-pool-art"' in response.text
        assert 'aria-busy="false"' in response.text
        assert '"title": "Prepared ' in response.text
    assert calls == []


def test_genre_selection_leaves_other_requests_responsive(fresh_workflow_home, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from yt_playlist.rec import stored_home

    _, client = fresh_workflow_home
    started, release = threading.Event(), threading.Event()
    select_prepared = stored_home.unmodeled_cards

    def select_with_pause(reader, now, **options):
        if options['include'] == {'jazz', 'techno'}:
            started.set()
            assert release.wait(10)
        return select_prepared(reader, now, **options)

    monkeypatch.setattr(stored_home, "unmodeled_cards", select_with_pause)
    with ThreadPoolExecutor(max_workers=2) as requests:
        making = requests.submit(client.post, "/home/mix-genres", data={"genres": ["jazz", "techno"]})
        try:
            assert started.wait(2)
            status = requests.submit(client.get, "/openapi.json").result(timeout=2)
            assert status.status_code == 200 and not making.done()
        finally:
            release.set()
        response = making.result(timeout=5)
        assert response.status_code == 200
        assert '"title": "Prepared ' in response.text


def test_prepared_fresh_tracks_honor_feedback_and_library_changes(store):
    tracks = [dict(key=identity_key(f"New {i}", f"Artist {i}"), title=f"New {i}", artist=f"Artist {i}",
                   video_id=f"v{i}", genre="House" if i < 12 else "Techno") for i in range(24)]
    seed_bundle_subjects(store, {}, fresh=tracks)
    for track in tracks:
        seed_discovered_enrichment(store, track['key'], track['genre'], None)
    publish_bundles(store, {}, 1, fresh=tracks)
    store.tracks.upsert_track("v0", "New 0", "Artist 0", None, None)
    store.rec_model.record_feedback("for_you", tracks[1]["key"], "dismiss", now=2)
    store.rec_model.set_weight("genre:techno", 0.0, lo=0, now=2)
    chosen = fresh_pool.pick(store, 3, ["house"])
    assert len(chosen) == 10
    assert not {tracks[0]["key"], tracks[1]["key"]} & {t["key"] for t in chosen}
    assert fresh_pool.pick(store, 3, ["house", "techno"]) == []


def test_failed_or_empty_search_stops_polling_and_allows_retry(store, monkeypatch, prepared_fresh_home):
    def fail(*args, **kwargs):
        from yt_playlist.core.action_errors import ActionInputError
        raise ActionInputError('fresh_account_required')
    stub_acquisition(monkeypatch, fail)
    client = prepared_client(store)
    response = client.post("/home/fresh-pool", data={"include_genres": ["jazz"]})
    # The background task can finish before the POST returns.
    match = re.search(r'hx-get="/home/fresh-pool/(\d+)"', response.text)
    if match:
        for _ in range(100):
            response = client.get(f"/home/fresh-pool/{match[1]}")
            if 'aria-busy="false"' in response.text:
                break
            time.sleep(.01)
    assert "Connect YouTube Music" in response.text
    assert 'hx-trigger="every 2s"' not in response.text
    assert 'aria-label="Find fresh songs"' in response.text
    assert client.post("/home/fresh-pool", data={"include_genres": ["invalid"]}).status_code == 400
    assert client.get("/home/fresh-pool/999999").status_code == 404


def test_completed_search_with_insufficient_tracks_is_retryable(empty_search_home, monkeypatch):
    from yt_playlist.rec import candidate_refresh
    store, client = empty_search_home
    stub_acquisition(monkeypatch, lambda *args, **kwargs: 0)
    monkeypatch.setattr(surfaces, "cold_candidates", lambda *args, **kwargs: [])
    # This route owns completed/deferrable empty-search handling. Ranking has
    # independent owners; retain real candidate publication and job settlement.
    monkeypatch.setattr(mode_inputs, '_calculate_bundles', lambda *args, **kwargs: ({}, []))
    previous = None
    for deferred in (False, True):
        if deferred:
            candidate_refresh.checked(store, 940)
        response = client.post("/home/fresh-pool", data={"include_genres": ["jazz"]})
        assert client.app.state.ctx.work.wait(20)
        job = client.app.state.ctx.jobs.latest('fresh_pool', {'include_genres': ['jazz'], 'avoid_genres': []})
        assert job is not None and job is not previous
        previous = job
        match = re.search(r'hx-get="/home/fresh-pool/(\d+)"', response.text)
        if deferred:
            assert match
            assert job.outcome == 'waiting' and not job.done
            waiting = client.get(f'/home/fresh-pool/{job.id}')
            assert 'Not enough matching songs yet' not in waiting.text
            assert 'hx-trigger="every 2s"' in waiting.text
            assert pool_composition.prepare_fresh(store, 4540) is not None
        if match:
            for _ in range(100):
                response = client.get(f"/home/fresh-pool/{match[1]}")
                if 'aria-busy="false"' in response.text:
                    break
                time.sleep(.01)
        assert "Not enough matching songs yet" in response.text
        assert 'hx-trigger="every 2s"' not in response.text


def test_board_refresh_checks_completed_search_before_declaring_old_slot_empty(fresh_workflow_home, monkeypatch):
    store, client = fresh_workflow_home
    response = client.post('/home/mix-genres', data={'genres': ['jazz', 'techno']})
    assert 'Discover a fresh mix' in response.text
    parameters = {'include_genres': ['jazz', 'techno'], 'avoid_genres': []}
    job, created = client.app.state.ctx.jobs.create_or_rejoin('fresh_pool', parameters)
    assert created
    waiting = client.get('/home/cards')
    assert f'hx-get="/home/fresh-pool/{job.id}"' in waiting.text
    tracks = []
    for index in range(12):
        title, artist = f'Newly published {index}', f'New artist {index}'
        key = identity_key(title, artist)
        tracks.append({'key': key, 'title': title, 'artist': artist, 'video_id': f'new{index}',
                       'genre': 'Jazz' if index % 2 else 'Techno'})
    seed_publication_subjects(store, tracks, discoveries=[track['key'] for track in tracks], now=1000)
    for track in tracks:
        seed_discovered_enrichment(store, track['key'], track['genre'], None)

    def ranked(reader, now):
        return {'all': {'fresh': tracks}}, tracks

    monkeypatch.setattr(mode_inputs, '_calculate_bundles', ranked)
    assert pool_composition.prepare_fresh(store, 1000) is not None
    job.done = True
    # Refresh the board before the job's final poll. The published result is
    # already available to the live board, so it should render the new mix.
    refreshed = client.get('/home/cards')
    assert '"title": "Newly published ' in refreshed.text
    assert 'Not enough matching songs yet' not in refreshed.text
    final = client.get(f'/home/fresh-pool/{job.id}')
    assert final.text.count('"title": "Newly published ') == 12
    assert 'Save and play this mix' in final.text
    assert 'hx-trigger="every 2s"' not in final.text
    assert '"title": "Newly published ' in client.get('/home/cards').text
