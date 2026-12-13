from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import re
from threading import Event

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.home_fixture_support import home_control_routes, home_routes_only
from tests.store_fixture_support import (
    bounded_consumer_schema,
    uncontended_file_consumer_store as store,
    without_query_timing,
)
from tests.test_home_other_genres import (
    _publish_menu, genre_http_inputs, genre_routes, seed_genres,
    template_bytecode,
)
from tests.test_mode_cards_route import prepare_home
from yt_playlist.rec import graduation, mix_tuning, rec_params, score_weights, vibe_serving
from yt_playlist.web.app import create_app

pytestmark = pytest.mark.usefixtures('unlocked_home_controls', 'tuning_routes', 'genre_http_inputs',
                                    'native_sql_calls', 'without_query_timing')



@pytest.fixture
def tuning_routes(genre_routes, home_control_routes):
    """Keep genre inputs and real controls without unrelated Home routes."""


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('house', 'House'), ('jazz', 'Jazz'),
                                  ('techno', 'Techno'), ('trance', 'Trance'),
                                  ('ambient', 'Ambient'), ('gqom', 'Gqom'),
                                  ('indie rock', 'Indie Rock'), ('classical', 'Classical')),
                                 snapshot_guards=False) as schema:
        yield schema


def prepare_tuning_home(store, now):
    store.accounts.upsert_account("main", None, True)
    prepare_home(store, now)


def client_at(store, clock):
    iid = store.accounts.upsert_account("main", None, True)
    return TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: clock[0],
                                 background_work=False),
                      base_url="http://127.0.0.1")


@pytest.fixture
def home_clients(store):
    with ExitStack() as resources:
        def open_client(clock):
            client = client_at(store, clock)
            # TestClient's context closes the app lifespan; close the HTTP
            # client too, including if startup or the test fails.
            resources.callback(client.close)
            return resources.enter_context(client)

        yield open_client


@pytest.fixture
def prepared_tuning(store, genre_http_inputs, monkeypatch):
    # Keep real genre ranks, preference writes and deadlines. The Vibe
    # selection itself is covered by the Vibe route and browser tests.
    seed_genres(store, tracks_per_lane=4)
    store.accounts.upsert_account('main', None, True)
    payload = _publish_menu(store, 1000.0)
    selected = payload['menus'][0]['protos']
    # Deadline/reset workflows consume a completed selection. Keep every
    # original HTTP adjustment and real persisted state; genre ranking and
    # breadth-dependent selection retain their own tests.
    monkeypatch.setattr(vibe_serving, 'assemble', lambda *args, **kwargs: [
        {'lane': proto['lane'], 'mode_id': proto.get('mode_id'), 'label': proto['label'],
         'ranker': 'lane', 'tracks': deepcopy(proto['tracks'])} for proto in selected])
    # Breadth is the scalar this workflow edits. Supply the other registered
    # parameters as completed lower inputs instead of rereading their unchanged
    # settings during every fragment; breadth and all preference writes stay real.
    get_param = rec_params.get_param
    stable_parameters = {spec.name: get_param(store, spec.name) for spec in rec_params.PARAMS
                         if spec.name != 'breadth_bias'}
    monkeypatch.setattr(rec_params, 'get_param', lambda owner, name:
        get_param(owner, name) if name == 'breadth_bias' else stable_parameters[name])


def assert_cleared(store):
    assert store.rec_model.get_leans() == {}
    assert store.rec_model.hidden_facets() == set()
    assert rec_params.get_param(store, "breadth_bias") == 0
    assert not store.rec_proposals.get_proposals("home_genre_request")
    assert store.settings.get_setting("home_mix_vibe") is None
    assert store.settings.get_setting(mix_tuning.UPDATED_AT_SETTING) is None
    assert store.settings.get_setting(mix_tuning.VIBE_UPDATED_AT_SETTING) is None


def test_clear_resets_genre_selections_and_all_biases_together(store, prepared_tuning, home_clients):
    clock = [1000.0]
    client = home_clients(clock)
    store.rec_model.set_weight("genre:jazz", 1.4, now=clock[0])
    learned = store.rec_model.get_weights(now=clock[0])
    assert client.post("/home/vibe", data={"vibe": "relax"}).status_code == 200
    assert client.post("/home/mix-genres", data={"genres": ["jazz", "techno"]}).status_code == 200
    assert client.post("/home/steer", data={"axis": "genre:jazz", "weight": "2"}).status_code == 200
    assert client.post("/home/breadth", data={"breadth_bias": ".8"}).status_code == 200
    assert client.post("/home/fingerprint/add", data={"axis": "genre:gqom"}).status_code == 200
    assert client.post("/home/fingerprint/remove", data={"axis": "genre:techno"}).status_code == 200
    assert store.rec_proposals.get_proposals("home_genre_request")["include_genres"] == ["jazz", "techno"]
    assert set(store.rec_model.get_leans()) == {"genre:jazz", "genre:gqom"}
    assert store.rec_model.hidden_facets() == {"genre:techno"}
    assert rec_params.get_param(store, "breadth_bias") == .8
    assert store.settings.get_setting("home_mix_vibe") == "relax"
    assert store.settings.get_setting(mix_tuning.UPDATED_AT_SETTING) == "1000.0"
    assert store.settings.get_setting(mix_tuning.VIBE_UPDATED_AT_SETTING) == "1000.0"

    response = client.post("/home/fingerprint/reset")
    assert response.status_code == 200
    assert_cleared(store)
    assert store.rec_model.get_weights(now=clock[0]) == learned
    assert 'data-requested-genres=\'[]\'' in response.text
    assert 'hx-swap-oob="outerHTML"' in response.text  # mixes and controls update in one response
    assert "Reset mix adjustments" in response.text
    assert float(response.headers["X-Mix-Tuning-Remaining"]) == 0
    cards = re.split(r'<section class="gen-card card"[^>]*>', response.text)[1:]
    assert len(cards) == 4
    assert all('data-tracks=' in card and 'class="gen-focus"' in card for card in cards)
    assert all('aria-label="Save and play this mix"' in card for card in cards)


@pytest.mark.parametrize("path,data", [
    ("/home/vibe", {"vibe": "relax"}),
    ("/home/mix-genres", {"genres": "jazz"}),
    ("/home/other-genres", {"genres": '["Jazz"]'}),
    ("/home/breadth", {"breadth_bias": ".8"}),
    ("/home/steer", {"axis": "genre:jazz", "weight": "2"}),
    ("/home/fingerprint/add", {"axis": "genre:gqom"}),
    ("/home/fingerprint/remove", {"axis": "genre:jazz"}),
])
def test_waiting_controls_expire_at_idle_limit_without_reads_extending_it(
        store, path, data, prepared_tuning, home_clients):
    clock = [1000.0]
    client = home_clients(clock)
    response = client.post(path, data=data)
    assert response.status_code == 200
    assert float(response.headers["X-Mix-Tuning-Remaining"]) == mix_tuning.TTL_S

    clock[0] += mix_tuning.TTL_S - 1
    response = client.get("/home/cards")
    assert float(response.headers["X-Mix-Tuning-Remaining"]) == 1
    deadline = mix_tuning.VIBE_UPDATED_AT_SETTING if path == '/home/vibe' else mix_tuning.UPDATED_AT_SETTING
    assert store.settings.get_setting(deadline) == "1000.0"
    # A new client still sees the persisted expiry, rather than starting a new browser timer.
    clock[0] += 1
    reopened = home_clients(clock)
    assert reopened is not client
    assert store.settings.get_setting(deadline) == "1000.0"
    response = reopened.get("/home/fingerprint")
    assert response.status_code == 200
    assert 'data-requested-genres=\'[]\'' in response.text
    assert float(response.headers["X-Mix-Tuning-Remaining"]) == 0
    assert response.headers['X-Mix-Tuning-Active'] == 'false'
    # Reads expose expiry immediately; scheduled cleanup owns persisted removal.
    assert store.settings.get_setting(deadline) == '1000.0'
    reopened.app.state.ctx.work.command(mix_tuning.expire, store, clock[0])
    assert_cleared(store)


def test_last_adjustment_extends_window_and_new_session_drops_expired_choices(
        store, prepared_tuning, home_clients):
    clock = [1000.0]
    client = home_clients(clock)
    client.post("/home/mix-genres", data={"genres": "jazz"})
    clock[0] += mix_tuning.TTL_S // 2
    client.post("/home/steer", data={"axis": "genre:jazz", "weight": "2"})
    clock[0] = 1000 + mix_tuning.TTL_S
    client.get("/home/cards")
    assert store.rec_model.get_lean("genre:jazz") == 2
    assert store.rec_proposals.get_proposals("home_genre_request")["include_genres"] == ["jazz"]

    clock[0] += mix_tuning.TTL_S
    client.post("/home/breadth", data={"breadth_bias": ".5"})
    assert store.rec_model.get_leans() == {}
    assert store.rec_proposals.get_proposals("home_genre_request") == {}
    assert rec_params.get_param(store, "breadth_bias") == .5
    assert mix_tuning.remaining(store, clock[0]) == mix_tuning.TTL_S


def test_expired_controls_are_neutral_while_the_worker_holds_a_write(
        store, prepared_tuning, home_clients):
    clock = [1000.0]
    client = home_clients(clock)
    assert client.post('/home/steer', data={'axis': 'genre:jazz', 'weight': '2'}).status_code == 200
    assert client.post('/home/breadth', data={'breadth_bias': '.5'}).status_code == 200
    clock[0] += mix_tuning.TTL_S
    entered, release = Event(), Event()

    def hold_write():
        with store._lock:
            store.conn.execute('BEGIN IMMEDIATE')
            try:
                entered.set()
                assert release.wait(10)
            finally:
                store.conn.rollback()

    from yt_playlist.core.worker_coordinator import URGENT
    work = client.app.state.ctx.work
    pending = work.start_worker(hold_write, priority=URGENT)
    try:
        assert entered.wait(5)
        with ThreadPoolExecutor(1) as requests:
            try:
                response = requests.submit(client.get, '/home/fingerprint').result(5)
                assert response.status_code == 200
                assert response.headers['X-Mix-Tuning-Active'] == 'false'
                assert float(response.headers['X-Mix-Tuning-Remaining']) == 0
            finally:
                release.set()
    finally:
        release.set()
        pending.result(5)
    assert store.rec_model.get_lean('genre:jazz') == 2
    assert rec_params.get_param(store, 'breadth_bias') == .5
    work.command(mix_tuning.expire, store, clock[0])
    assert_cleared(store)


@pytest.mark.parametrize('observe_close', [False, True])
def test_preplay_taste_and_home_steering_belong_to_the_first_session(
        store, prepared_tuning, home_clients, observe_close):
    clock = [1000.]
    client = home_clients(clock)
    account = store.accounts.upsert_account('main', None, True)
    rec_params.set_weight(store, 'genre:jazz', 1.7, now=clock[0])
    response = client.post('/home/vibe', data={'vibe': 'relax'})
    assert float(response.headers['X-Mix-Tuning-Remaining']) == mix_tuning.TTL_S
    assert store.rec_model.get_session_weights(clock[0]) == {'genre:jazz': 1.7}

    store.history.record_play_event(account, 'first', 'first', 1060., source_timezone='UTC')
    clock[0] = 1061.
    response = client.get('/home/cards')
    assert float(response.headers['X-Mix-Tuning-Remaining']) == mix_tuning.TTL_S - 1
    assert store.settings.get_setting('home_mix_vibe') == 'relax'
    assert store.rec_model.get_session_weights(clock[0]) == {'genre:jazz': 1.7}

    store.player_events.record_player_event(account, 'bye', 'first', 60, 200, None, '{}', 1120.)
    if observe_close:
        clock[0] = 1121.
        response = client.get('/home/cards')
        assert float(response.headers['X-Mix-Tuning-Remaining']) == 0.
        assert store.rec_model.get_session_weights(clock[0]) == {}

    store.history.record_play_event(account, 'second', 'second', 1150., source_timezone='UTC')
    clock[0] = 1151.
    response = client.get('/home/cards')
    assert float(response.headers['X-Mix-Tuning-Remaining']) == 0.
    from yt_playlist.rec import home_vibe
    assert not home_vibe.current(store, clock[0])
    assert store.rec_model.get_session_weights(clock[0]) == {}


def test_vibe_expiry_restores_still_active_genre_controls_without_resetting_them(
        store, prepared_tuning, home_clients):
    from yt_playlist.rec import home_vibe
    clock = [1000.0]
    client = home_clients(clock)
    client.post('/home/vibe', data={'vibe': 'relax'})
    clock[0] += mix_tuning.TTL_S // 2
    client.post('/home/mix-genres', data={'genres': 'jazz'})
    client.post('/home/steer', data={'axis': 'genre:techno', 'weight': '2'})
    clock[0] = 1000 + mix_tuning.TTL_S
    client.get('/home/fingerprint')
    assert not home_vibe.current(store, clock[0])
    assert store.rec_model.get_lean('genre:techno') == 2
    assert store.rec_proposals.get_proposals('home_genre_request')['include_genres'] == ['jazz']
    assert mix_tuning.remaining(store, clock[0]) == mix_tuning.TTL_S // 2


def test_ordinary_expiry_keeps_a_newer_vibe_and_clearing_vibe_keeps_newer_controls(store, home_clients):
    clock = [1000.0]
    prepare_tuning_home(store, clock[0])
    client = home_clients(clock)
    client.post('/home/steer', data={'axis': 'genre:jazz', 'weight': '2'})
    clock[0] += mix_tuning.TTL_S // 2
    client.post('/home/vibe', data={'vibe': 'cruise'})
    clock[0] = 1000 + mix_tuning.TTL_S
    client.get('/home/cards')
    assert score_weights.facet_preferences(store, clock[0]).standing == {}
    assert store.rec_model.get_leans()  # A GET does not clean the writer's rows.
    assert store.settings.get_setting('home_mix_vibe') == 'cruise'
    assert mix_tuning.remaining(store, clock[0]) == mix_tuning.TTL_S // 2
    client.post('/home/breadth', data={'breadth_bias': '.8'})
    deadline = store.settings.get_setting(mix_tuning.UPDATED_AT_SETTING)
    client.post('/home/vibe', data={'vibe': ''})
    assert rec_params.get_param(store, 'breadth_bias') == .8
    assert store.settings.get_setting(mix_tuning.UPDATED_AT_SETTING) == deadline
    assert mix_tuning.remaining(store, clock[0]) == mix_tuning.TTL_S


def test_home_vibe_route_records_selection_and_explicit_clear_only(store, prepared_tuning, home_clients):
    from yt_playlist.rec import recurring_vibe_selections

    clock = [1000.0]
    prepare_tuning_home(store, clock[0])
    client = home_clients(clock)
    assert client.post('/home/vibe', data={'vibe': 'relax'}).status_code == 200
    rows = store.player_events.steering_observations(0, clock[0])
    assert len(rows) == 1 and rows[0]['axis'] == 'vibe:relax'
    assert recurring_vibe_selections.observations(store, 0, clock[0])[0].selected == 0
    clock[0] += mix_tuning.TTL_S
    client.get('/home/fingerprint')
    assert len(store.player_events.steering_observations(0, clock[0])) == 1
    assert client.post('/home/vibe', data={'vibe': 'relax'}).status_code == 200
    assert client.post('/home/vibe', data={'vibe': ''}).status_code == 200
    assert recurring_vibe_selections.observations(store, 0, clock[0]) == []


@pytest.mark.parametrize('selected_at', [7 * 3600 + 59 * 60., 23 * 3600 + 59 * 60.])
def test_home_vibe_route_clear_across_time_bucket_does_not_support_recurrence(
        store, prepared_tuning, home_clients, monkeypatch, selected_at):
    from yt_playlist.rec import recurring_vibe_selections

    monkeypatch.setattr(recurring_vibe_selections, 'active_session', lambda *_: None)
    monkeypatch.setattr(recurring_vibe_selections, 'choice_timezone', lambda *_: 'UTC')
    clock = [selected_at]
    prepare_tuning_home(store, clock[0])
    client = home_clients(clock)
    assert client.post('/home/vibe', data={'vibe': 'relax'}).status_code == 200
    clock[0] += 120
    assert client.post('/home/vibe', data={'vibe': ''}).status_code == 200
    assert recurring_vibe_selections.observations(store, 0, clock[0]) == []
    clock[0] += 86400
    assert client.post('/home/vibe', data={'vibe': 'relax'}).status_code == 200
    rows = recurring_vibe_selections.observations(store, 0, clock[0])
    assert len(rows) == 1
    assert recurring_vibe_selections.developing(rows) == []


@pytest.mark.parametrize("consumer", ["cards", "scoring", "discovery", "graduation"])
def test_expired_biases_stop_affecting_recommendations_without_opening_controls(store, consumer, home_clients):
    clock = [1000.0]
    prepare_tuning_home(store, clock[0])
    client = home_clients(clock)
    client.post("/home/steer", data={"axis": "genre:jazz", "weight": "2"})
    client.post("/home/breadth", data={"breadth_bias": ".5"})
    clock[0] += mix_tuning.TTL_S
    if consumer == "cards":
        client.get("/home/cards")
    elif consumer == "scoring":
        assert score_weights._axis_weights_for(store, [], now=clock[0]) is None
    elif consumer == "discovery":
        assert score_weights.discovery_facet_weight(store, "jazz", clock[0]) == 1
    else:
        graduation.graduate_slider_exposure(store, clock[0])
    assert score_weights.facet_preferences(store, clock[0]).standing == {}
    client.app.state.ctx.work.command(mix_tuning.expire, store, clock[0])
    assert_cleared(store)
    assert store.rec_model.get_weights(now=clock[0]) == {}


def test_temporary_bias_does_not_become_learned_taste_across_midnight(store, home_clients):
    clock = [86400.0 - 60]
    prepare_tuning_home(store, clock[0])
    client = home_clients(clock)
    client.post("/home/steer", data={"axis": "genre:jazz", "weight": "2"})
    graduation.graduate_slider_exposure(store, clock[0])
    clock[0] += 120
    graduation.graduate_slider_exposure(store, clock[0])
    assert store.rec_signals.theme_rows() == []
    assert store.rec_model.get_weights(now=clock[0]) == {}


def test_repeated_steering_learns_after_the_temporary_controls_expire(
        store, prepared_tuning, home_clients, monkeypatch):
    from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE, SESSION_IDLE_S
    from yt_playlist.rec import permanent_taste, transient
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import taste as taste_routes

    build_all = webapp.build_all
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [*build_all(ctx), taste_routes.build(ctx)])
    clock = [60 * 86400. + 12 * 3600.]
    client = home_clients(clock)
    account = store.accounts.upsert_account('main', None, True)
    start = clock[0]

    def home(axis, weight):
        assert client.post('/home/steer', data={'axis': axis, 'weight': str(weight)}).status_code == 200

    def taste(family, choice):
        position = {'less': '0', 'usual': '1', 'more': '2', 'exclude': 'exclude'}[choice]
        assert client.post('/taste/genre-preference', data={'family': family, 'choice': position}).status_code == 200

    # An adjustment with no playback before it expires doesn't become a vote.
    taste('jazz', 'less')
    for day in range(1, 5):
        at = start + day * 86400.
        clock[0] = at
        if day != 1:
            store.history.record_play_event(account, 'other', 'other', at, source_timezone='UTC')
        clock[0] += 1
        home('genre:jazz', .8)
        clock[0] += 1
        home('genre:jazz', 1.4)
        home('genre:jazz', 1.4)
        taste('techno', 'less')
        taste('techno', 'less')
        taste('trance', 'more' if day < 3 else 'less')
        taste('ambient', 'exclude')
        if day == 1:
            home('era:2000', 1.4)
            home('era:2000', .8)
            home('era:2000', 1.4)
            store.history.record_play_event(account, 'other', 'other', at + 3, source_timezone='UTC')
        assert store.rec_model.get_lean('genre:jazz') == 1.4
        assert store.rec_model.get_session_weights(clock[0])['genre:techno'] == .8

    clock[0] += SESSION_IDLE_S + 5
    mix_tuning.expire(store, clock[0])
    assert store.rec_model.get_leans() == {}
    assert store.rec_model.get_session_weights(clock[0]) == {}
    events = transient.recent_steering(store, clock[0])
    assert {event['axis'] for event in events} == {'genre:jazz', 'genre:techno', 'genre:trance'}
    assert [event['direction'] for event in events if event['axis'] == 'genre:jazz'] == [1] * 4
    assert [event['direction'] for event in events if event['axis'] == 'genre:techno'] == [-1] * 4
    leans = transient.facet_leans(store, clock[0])
    assert leans['genre:jazz'] > 0.
    assert leans['genre:techno'] < 0.

    for _ in range(10):
        if not permanent_taste.prepare(store, clock[0]):
            break
    else:
        pytest.fail('Permanent taste replay did not finish')
    published = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    assert published['weights']['genre:jazz'] > 1.
    assert 0. < published['weights']['genre:techno'] < 1.
    assert 'genre:trance' not in published['weights']
    assert 'genre:ambient' not in published['facets']
    assert 'era:2000' not in published['facets']
    assert len(published['evidence']['genre:jazz']) == 4
    assert all(event['source'] == 'Mix Tapes steering' for event in published['evidence']['genre:jazz'])
    response = client.get('/taste/learning/evidence',
                          params={'facet': 'genre:techno', 'through': published['through']})
    assert response.status_code == 200
    assert 'Taste Model steering' in response.text
    assert 'Counts as 1 like toward recommending less music like this.' in response.text
