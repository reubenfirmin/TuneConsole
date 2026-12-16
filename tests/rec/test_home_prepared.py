"""Live Home serving and independent shelf preparation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import logging
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from tests.conftest import FakeClient
from tests.home_fixture_support import home_routes_only, publish_menu, returning_listener, service
from tests.onboarding_support import publish_live_mix_inputs
from tests.test_music_search import wait_for_projection
from tests.store_fixture_support import (_file_consumer_store, bounded_consumer_schema,
                                         initialize_consumer, reuse_reporting_reader)
from yt_playlist.repos import schema_inspection
from yt_playlist.composition import pool_composition
from yt_playlist.core.activity import Activity
from yt_playlist.composition.store import Store
from yt_playlist.rec import home_prepared, home_themes, recording_ranking, taste_analysis
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.web.app import create_app

MENU_GENRES = (('jazz', 'Jazz'), ('techno', 'Techno'), ('classical', 'Classical'),
               ('ambient', 'Ambient'), ('trance', 'Trance'), ('indie rock', 'Indie Rock'),
               ('house', 'House'))

@pytest.fixture(scope='module')
def cached_menu_schema():
    with bounded_consumer_schema(MENU_GENRES) as schema:
        yield schema

@pytest.fixture
def menu_publication_store(tmp_path, cached_menu_schema, monkeypatch):
    """Private real publication/reopen SQL without unrelated taxonomy input."""
    from yt_playlist.core.db_diagnostics import DiagnosticConnection
    from yt_playlist.core.db_handles import Connection

    # These synchronous publication consumers keep real files, SQLite and
    # transactions. Per-query handle admission/diagnostics are lower owners.
    for operation in ('execute', 'executemany'):
        monkeypatch.setattr(DiagnosticConnection, operation, getattr(Connection, operation))
    database = Store(tmp_path / 'published-home.db')
    with closing(database.conn):
        database.conn.execute('PRAGMA synchronous=OFF')
        initialize_consumer(database, cached_menu_schema)
        database.conn.execute('PRAGMA wal_autocheckpoint=0')
        with (reuse_reporting_reader(database, monkeypatch),
              schema_inspection.reuse_tables(database.conn)):
            yield database

@pytest.fixture
def metadata_import(store):
    """Four genuinely imported songs for the metadata/publication race."""
    for i in range(4):
        store.tracks.upsert_track(f'import-{i}', f'Song {i}', f'Artist {i}', None, None)
    return store

@pytest.fixture
def cached_home_http(monkeypatch, home_routes_only, request):
    """Keep actual HTTP rendering without unrelated route/provider setup."""
    if 'store' in request.fixturenames:
        request.getfixturevalue('store')
    from fastapi import APIRouter
    from yt_playlist.providers import genres
    from yt_playlist.web.routes import home_artist_start, home_generation, home_growth, home_onboarding, home_tv

    monkeypatch.setattr(genres, 'configure', lambda *args, **kwargs: None)
    # Keep Home's actual document composition, card/control/discovery routes,
    # and middleware. These consumers do not request the other feature routes.
    for module in (home_artist_start, home_generation, home_growth, home_onboarding, home_tv):
        monkeypatch.setattr(module, 'build', lambda ctx: APIRouter())
    client_type = TestClient
    with ExitStack() as clients:
        monkeypatch.setattr(__name__ + '.TestClient',
            lambda *args, **kwargs: clients.enter_context(client_type(*args, **kwargs)))
        yield

def test_album_budget_deferral_keeps_live_mixes_and_last_good_album_context(
        store, monkeypatch, cached_home_http):
    from yt_playlist.core.activity import WorkBudgetExceeded
    from yt_playlist.rec import album_choices, choice_evidence
    from yt_playlist.rec.worker_tasks import ServingTasks
    iid = store.accounts.upsert_account('main', None, True)
    returning_listener(store, 'mixes', now=1000)
    tracks = publish_live_mix_inputs(store)
    # The worker rebuilds completed usage from evidence during this run.
    previous = choice_evidence.issue(store, 'mixes', [{'id': 'previous-mix'}], 990, context={})
    assert choice_evidence.respond(store, previous, 'choice', 991, option_id='previous-mix')
    assert choice_evidence.respond(store, previous, 'start', 992, option_id='previous-mix')
    from yt_playlist.composition import playback_feedback
    while store.playback_feedback.pending():
        playback_feedback.drain(store)
    albums = {'items': [{'browse_id': 'last-good', 'title': 'Retained album'}],
              'context': {'model': 'original album prediction'}}
    store.rec_proposals.put_proposals(album_choices.SURFACE, albums, 999)

    def exhausted(*args):
        raise WorkBudgetExceeded('Album preparation exceeded its independent budget')

    monkeypatch.setattr(album_choices, 'prepare', exhausted)
    tasks = ServingTasks(SimpleNamespace(store=store, now_fn=lambda: 1000, client_provider=lambda: {},
        logger=logging.getLogger(__name__)), lambda name, target, *args, **kwargs: target(*args, **kwargs))
    assert tasks.home()  # Albums request another attempt through the existing Home backoff.
    assert store.rec_proposals.get_proposals(album_choices.SURFACE) == albums
    assert store.rec_proposals.choice_usage()['episodes']['mixes'] == 1
    assert store.rec_proposals.get_proposals('home_prepared') is None
    client = TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1000,
                                   background_work=False), base_url='http://127.0.0.1')
    response = client.get('/home/cards')
    assert response.status_code == 200
    assert 'data-preparing="false"' in response.text
    assert response.text.count('class="gen-card card"') == 4
    assert all(f'"key": "{track["key"]}"' in response.text for track in tracks)

def test_reporting_failure_does_not_prevent_live_mixes(store, cached_home_http):
    from yt_playlist.rec import choice_evidence
    from yt_playlist.rec.worker_tasks import ServingTasks

    iid = store.accounts.upsert_account('main', None, True)
    returning_listener(store, 'mixes', now=1000)
    tracks = publish_live_mix_inputs(store)

    def stage(name, target, *args, **kwargs):
        if target is choice_evidence.refresh_report:
            raise OSError('Report publication failed')
        return target(*args, **kwargs)
    tasks = ServingTasks(SimpleNamespace(store=store, now_fn=lambda: 1000,
        client_provider=lambda: {}, logger=logging.getLogger(__name__)), stage)
    with pytest.raises(OSError, match='Report publication failed'):
        tasks.home()
    assert store.rec_proposals.get_proposals('home_prepared') is None
    client = TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1000,
                                   background_work=False), base_url='http://127.0.0.1')
    response = client.get('/home/cards')
    assert response.status_code == 200
    assert 'data-preparing="false"' in response.text
    assert response.text.count('class="gen-card card"') == 4
    assert all(f'"key": "{track["key"]}"' in response.text for track in tracks)

def test_explicit_metadata_choice_during_build_allows_captured_candidate_heads_to_finish(metadata_import, monkeypatch):
    from tests import catalog_write_support as catalog

    store = metadata_import
    entries = sorted(store.tracks.track_ids_for_videos([f'import-{i}' for i in range(4)]).values())
    assert len(entries) == 4
    pool_composition.scheduled(store, 1000)
    calculate = recording_ranking._placements

    def choose_during_calculation(reader, subjects, cached, now, cuts):
        result = calculate(reader, subjects, cached, now, cuts)
        with store.conn:
            catalog.choose_field(store.conn, entries[0], 'genre', 'House', 'user', now=now)
        return result

    applied = []
    orig_apply = store.recommendations.apply_ranking_batch
    def record_apply(placements, progress, now, cuts=None):
        applied.append(now)
        return orig_apply(placements, progress, now, cuts)

    monkeypatch.setattr(recording_ranking, '_placements', choose_during_calculation)
    monkeypatch.setattr(store.recommendations, 'apply_ranking_batch', record_apply)
    pool_composition.scheduled(store, 1001)
    assert applied == [1001]
    assert store.conn.execute("SELECT count(*) FROM recommendation_candidates").fetchone()[0]
    assert store.tracks.track_detail('import-0')['genre'] == 'House'

@pytest.mark.parametrize('method,path', [
    ('get', '/'), ('get', '/home/cards'), ('get', '/?panel=directions&fragment=1'),
    ('get', '/home/discovery'), ('get', '/home/genres'),
    ('post', '/home/refresh-cards'), ('post', '/home/refresh-card/wheelhouse'),
], ids=['page', 'cards', 'feed', 'discovery', 'genres', 'refresh', 'refresh-wheelhouse'])
def test_ordinary_home_assembles_from_ranks_without_loading_a_finished_board(
        store, monkeypatch, method, path):
    from yt_playlist.rec import account_growth

    publish_live_mix_inputs(store, tracks_per_lane=8)
    taste_analysis.prepare_library_summary(store, 1000)
    returning_listener(store, 'mixes', now=1000)
    # Progression and HTML have dedicated coverage. Keep real rank selection and routing.
    from fastapi import APIRouter, Response
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, home

    rendered = []
    templates = webapp.Jinja2Templates

    def serving_templates(*args, **kwargs):
        result = templates(*args, **kwargs)

        def render(request, name, context, **options):
            rendered.append((request.url.path, name, context))
            return Response(media_type='text/html', **options)

        monkeypatch.setattr(result, 'TemplateResponse', render)
        return result

    monkeypatch.setattr(webapp, 'Jinja2Templates', serving_templates)
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [app_update.build(ctx), home.build(ctx)])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())
    monkeypatch.setattr(webapp, '_install_idle_shutdown', lambda *a: None)
    def forbidden(*a, **kw):
        pytest.fail('Serving requested a finished Mix Tape board')
    for name in ('load', 'peek', 'cards', 'prepare_mixes'):
        assert not hasattr(home_prepared, name)
    state = account_growth.view(store, 1000)
    assert state['ready_formats']['mixes']
    iid = store.accounts.upsert_account("main", None, True)
    store.settings.set_setting("last_sync_at", "1000")
    store.settings.set_setting("onboard_dismissed", "1")
    with TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1001,
                               background_work=False),
                    base_url="http://127.0.0.1") as client:
        response = getattr(client, method)(path)
        assert response.status_code == 200
        if path == '/':
            assert rendered[-1][2]['home_default_panel'] == 'directions'
            assert rendered[-1][2]['home_panel_deferred']
            response = client.get('/?panel=directions&fragment=1')
            assert response.status_code == 200
        if path in ("/", "/home/cards", "/?panel=directions&fragment=1"):
            rendered_path, _, context = rendered[-1]
            expected_path = '/' if path == '/?panel=directions&fragment=1' else path
            assert rendered_path == expected_path
            assert not context['preparing']
            assert {proto['lane'] for proto in context['protos']} == {
                'wheelhouse', 'explore', 'comfort', 'fresh'}
            assert all(proto['tracks'] for proto in context['protos'])

def test_visible_live_home_without_modes_records_exposures(store, cached_home_http):
    iid = store.accounts.upsert_account("main", None, True)
    store.settings.set_setting("last_sync_at", "1000")
    returning_listener(store, 'mixes', now=1000)
    tracks = publish_live_mix_inputs(store)
    client = TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1000),
                        base_url="http://127.0.0.1")

    response = client.get("/")
    assert response.status_code == 200
    assert 'id="onboarding-feed"' not in response.text
    assert 'data-home-skeleton' in response.text
    response = client.get('/?panel=directions&fragment=1')
    assert response.status_code == 200
    assert 'id="home-feed"' in response.text
    assert 'data-preparing="false"' in response.text
    assert all(f'"key": "{track["key"]}"' in response.text for track in tracks)
    wait_for_projection(store.playback_feedback.pending, 0)
    offers = store.rec_ledger.evidence().records('opportunity')
    assert len(offers) == 1 and offers[0]['format'] == 'mixes'
    assert len(offers[0]['options']) == 4
    assert store.rec_ledger.scorecard_inputs(0, 2000)[0] == []
    offered = {t["identity_key"]: t["offered_count"] for t in store.discovery.get_discovered_tracks()}
    # A displayed mix exposes its theme, not each song it might later play.
    assert offered == {key: 0 for key in offered}
    held = store.rec_proposals.get_proposals('home_choice')
    for path in ('/home/cards', '/'):
        repeated = client.get(path)
        assert repeated.status_code == 200
        if path == '/':
            assert 'data-home-skeleton' in repeated.text
            repeated = client.get('/?panel=directions&fragment=1')
            assert repeated.status_code == 200
        assert 'data-preparing="false"' in repeated.text
        assert all(f'"key": "{track["key"]}"' in repeated.text for track in tracks)
        wait_for_projection(store.playback_feedback.pending, 0)
        assert store.rec_ledger.evidence().records('opportunity') == offers
        assert store.rec_proposals.get_proposals('home_choice') == held

def test_live_empty_slot_stays_clickable_and_polls_for_a_replacement(store, cached_home_http):
    publish_live_mix_inputs(store, count=1)
    iid = store.accounts.upsert_account('main', None, True)
    returning_listener(store, 'mixes', now=1000)
    client = TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1001),
                        base_url='http://127.0.0.1')
    response = client.get('/?panel=directions&fragment=1')
    assert response.status_code == 200
    assert 'id="gen-wheelhouse"' in response.text
    assert 'hx-post="/home/library-pool"' in response.text
    assert 'hx-get="/home/cards?prepare_attempt=1"' in response.text
    assert 'model keeps learning' not in response.text
    assert 'id="gen-more"' not in response.text

def test_cold_requests_coalesce_home_work_without_requesting_a_model_fit(store, monkeypatch):
    worker = RecWorker(SimpleNamespace(store=store, work=Activity(), logger=logging.getLogger(__name__),
                                       now_fn=lambda: 1000))
    launches = []
    monkeypatch.setattr(worker, "_start_loop", lambda: launches.append(True))
    for _ in range(10):
        worker._schedule(full=False, home=True)
    assert launches == [True] and worker.jobs.has('home')
    assert not worker.jobs.has('full') and not worker.jobs.has('modes')
    worker.shutdown()

@pytest.fixture
def shutdown_sql_store(tmp_path, cached_menu_schema):
    # This owner reaches an actual cancellable recursive query before ranking.
    # Completed candidate/menu construction belongs to the other Home owners.
    # Keep instrumented handle admission, fresh readers and real revision guards.
    with _file_consumer_store(tmp_path, cached_menu_schema) as database:
        yield database

def test_ui_remains_available_during_library_summary_sql_and_shutdown_interrupts(
        shutdown_sql_store, monkeypatch):
    store = shutdown_sql_store
    started = threading.Event()
    writer = store.conn
    def slow(reader, **kwargs):
        assert reader.conn is not writer
        assert reader.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        reader.conn.create_function("started", 0, lambda: (started.set(), 0)[1])
        reader.conn.execute("WITH RECURSIVE slow(n) AS (VALUES(started()) UNION ALL SELECT n+1 "
                            "FROM slow WHERE n<1000000000) SELECT sum(n) FROM slow").fetchone()
    monkeypatch.setattr(home_themes, "genre_options", slow)
    work = Activity()
    work.coordinator.writer = store
    worker = RecWorker(SimpleNamespace(store=store, work=work, logger=logging.getLogger(__name__),
                                       now_fn=lambda: 1000))
    def interact():
        with store.read_view() as reader:
            return reader.recommendations.pool('home', 'all', 'wheelhouse')
    try:
        worker.projections.request('library_taste')
        assert started.wait(5)
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(interact).result(2) is None
        worker.shutdown()
        assert worker.work.wait(3)
        worker.finish_shutdown()
    finally:
        worker.shutdown()
        work.close_admission()
        try:
            assert worker.work.wait(5)
            worker.finish_shutdown()
        finally:
            work.coordinator.shutdown()
            assert work.coordinator.join(5)

@pytest.fixture
def store(tmp_path, cached_menu_schema, monkeypatch):
    with _file_consumer_store(tmp_path, cached_menu_schema) as database:
        with reuse_reporting_reader(database, monkeypatch):
            yield database


@pytest.fixture
def cached_menu(store):
    """Candidate inputs only; the historical fixture name has no stored menu."""
    return publish_menu(store)


@pytest.mark.parametrize('attempt,next_attempt,interval', [(0, 1, 3), (999, 10, 30)])
def test_startup_cards_keep_polling_until_ranks_arrive(store, cached_home_http,
                                                     attempt, next_attempt, interval):
    returning_listener(store, 'mixes', now=1000)
    client = TestClient(create_app(store, lambda: {}, now_fn=lambda: 1000,
                                   background_work=False), base_url='http://127.0.0.1')
    response = client.get(f'/home/cards?prepare_attempt={attempt}')
    assert response.status_code == 200
    assert f'hx-get="/home/cards?prepare_attempt={next_attempt}"' in response.text
    assert (
        f'hx-trigger="every {interval}s '
        "[document.visibilityState === 'visible' && document.getElementById('home-mode-cards')?.offsetParent !== null]\""
        in response.text
    )
    publish_live_mix_inputs(store)
    recovered = client.get(f'/home/cards?prepare_attempt={next_attempt}')
    assert recovered.status_code == 200
    assert 'hx-get="/home/cards?prepare_attempt=' not in recovered.text
    assert 'data-tracks=' in recovered.text
