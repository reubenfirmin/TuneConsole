"""Late acquisition and finalization must never publish into another draft generation."""
import threading

import pytest

from tests.web.test_road_trip_routes import (
    _app, _recipe, _recipe_form, _stub_pools, road_trip_schema, store,
)
from tests.web.test_road_trip_routes import road_trip_schema as _pristine_current_schema
from tests import road_trip_support as road_trip
from yt_playlist.controllers.road_trip_acquisition import RoadTripAcquisition
from yt_playlist.controllers.road_trip_transitions import RoadTripTransitions
from yt_playlist.core.activity import Activity
from yt_playlist.core.worker_coordinator import BACKGROUND, checkpoint
from yt_playlist.web.routes import road_trip as routes
from tests.home_fixture_support import without_metadata_providers
from tests.store_fixture_support import (
    native_sql_calls, uncontended_file_consumer_store, without_query_timing,
)


pytestmark = pytest.mark.usefixtures('without_query_timing')


def deferred_workers(monkeypatch):
    workers = []

    def start(work, target):
        # Control admission timing while retaining the real background role.
        workers.append(lambda: work.coordinator.call(target, name='road trip', priority=BACKGROUND))

    monkeypatch.setattr(Activity, 'start_worker', start)
    return workers


@pytest.fixture(autouse=True)
def generation_routes(monkeypatch, without_metadata_providers):
    from fastapi import APIRouter
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes

    # These requests own recipe generation/revision handling and the actual
    # Road Trip HTML. Other pages and provider configuration are lower inputs.
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [
        module.build(ctx) for module in (app_update, audio_vibes, routes)])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())
    monkeypatch.setattr(webapp, '_install_idle_shutdown', lambda *args: None)


@pytest.mark.parametrize('replacement', ['build', 'edit', 'balance', 'delete', 'delete-recipe'])
@pytest.mark.parametrize('old_failure', [False, True])
@pytest.mark.parametrize('phase', ['theirs', 'mine'])
def test_slow_worker_cannot_replace_or_finish_newer_work(store, monkeypatch, replacement, old_failure, phase):
    _stub_pools(monkeypatch, store)
    workers = deferred_workers(monkeypatch)
    client, _ = _app(store)
    rid = _recipe(store)
    if phase == 'mine':
        start = RoadTripTransitions.start

        def own_facts_build(*args, **kwargs):
            state = start(*args, **kwargs)
            state.update(pending=[], building=True, own_facts_left=1)
            return state

        monkeypatch.setattr(RoadTripTransitions, 'start', own_facts_build)
    assert client.post(f'/road_trip/recipes/{rid}/build').status_code == 200
    first = store.road_trip.get_road_trip_draft(rid)
    entered, release = threading.Event(), threading.Event()
    failures = []
    method = 'add' if phase == 'theirs' else 'fill'
    acquire = getattr(RoadTripAcquisition, method)

    def paused(owner, state, *args):
        if state['generation'] == first['generation']:
            entered.set()
            # Model the provider wait's explicit safe handoff, so the urgent
            # replacement executes before this same acquisition resumes.
            while not release.wait(.025):
                checkpoint()
            if old_failure:
                raise RuntimeError('Old acquisition failed')
        return acquire(owner, state, *args)

    monkeypatch.setattr(RoadTripAcquisition, method, paused)

    def run_old():
        try:
            workers[0]()
        except RuntimeError as exc:
            failures.append(str(exc))

    old = threading.Thread(target=run_old)
    old.start()
    try:
        assert entered.wait(5)
        if replacement == 'build':
            response = client.post(f'/road_trip/recipes/{rid}/build')
        elif replacement == 'edit':
            response = client.post('/road_trip/recipes', data={
                'id': str(rid), 'name': 'Edited trip', 'artists': '["Tame Impala"]',
                'genres': '[]', 'target_minutes': '60'})
        elif replacement == 'balance':
            response = client.post('/road_trip/recipes', data=_recipe_form(store, rid, own_pct=30, familiarity_pct=75))
        elif replacement == 'delete':
            response = client.delete(f'/road_trip/draft/{rid}')
        else:
            response = client.delete(f'/road_trip/recipes/{rid}')
        assert response.status_code == 200
        newer = store.road_trip.get_road_trip_draft(rid)
        if newer is not None:
            assert newer['generation'] != first['generation'] and newer['building']
            assert newer['pending'] or newer['own_facts_left']
            # Polling must recognize the replacement's registered job even
            # though it has not started, and must not settle it as orphaned.
            assert client.get(f'/road_trip/draft/{rid}/progress').status_code == 200
            assert store.road_trip.get_road_trip_draft(rid) == newer
    finally:
        release.set()
        old.join(5)
    assert not old.is_alive()
    assert failures == (['Old acquisition failed'] if old_failure else [])
    assert store.road_trip.get_road_trip_draft(rid) == newer
    # A late failure cannot annotate the replacement's rendered state either.
    if newer is not None:
        assert 'Old acquisition failed' not in client.get(f'/road_trip/draft/{rid}/progress').text
        assert store.road_trip.get_road_trip_draft(rid) == newer
    for worker in workers[1:]:
        worker()
    done = store.road_trip.get_road_trip_draft(rid)
    if newer is None:
        assert done is None
    else:
        assert done['generation'] == newer['generation']
        assert not done['building'] and not done['pending'] and not done['build_error']
        if replacement == 'edit':
            assert done['name'] == 'Edited trip' and done['target_minutes'] == 60
        if replacement == 'balance':
            recipe = store.road_trip.get_road_trip_recipe(rid)
            assert done['own_pct'] == recipe['own_pct'] == 30
            assert done['familiarity_pct'] == recipe['familiarity_pct'] == 75
    assert 'road_trip' not in client.app.state.ctx.work.active
    assert client.app.state.ctx.work.wait(5)


def test_overlapping_edits_invalidate_queued_workers_and_current_failure_settles(
        native_sql_calls, uncontended_file_consumer_store, monkeypatch):
    # The queued jobs own draft generations and revisions. Library-snapshot
    # coordination is a completed lower input; draft SQL and files stay real.
    store = uncontended_file_consumer_store
    _stub_pools(monkeypatch, store)
    workers = deferred_workers(monkeypatch)
    client, _ = _app(store)
    ctx = client.app.state.ctx
    try:
        rid = _recipe(store)
        client.post(f'/road_trip/recipes/{rid}/build')
        for pct in (20, 60, 80):
            client.post('/road_trip/recipes', data=_recipe_form(store, rid, own_pct=100-pct, familiarity_pct=pct))
        latest = store.road_trip.get_road_trip_draft(rid)
        calls = []

        def failed(owner, state, *_args):
            calls.append(state['generation'])
            raise RuntimeError('Current acquisition failed')

        monkeypatch.setattr(RoadTripAcquisition, 'add', failed)
        for worker in workers[:-1]:
            worker()
        assert not calls and store.road_trip.get_road_trip_draft(rid) == latest
        with pytest.raises(RuntimeError, match='Current acquisition failed'):
            workers[-1]()
        assert 'road_trip' not in ctx.work.active
        assert ctx.work.wait(0)
        done = store.road_trip.get_road_trip_draft(rid)
        assert calls == [latest['generation']] and done['own_pct'] == 20
        recipe = store.road_trip.get_road_trip_recipe(rid)
        assert recipe['own_pct'] == 20 and done['familiarity_pct'] == recipe['familiarity_pct'] == 80
        assert done['build_error'] == 'Current acquisition failed'
        assert not done['building'] and not done['pending']
        for url in (f'/road_trip/draft/{rid}/progress', '/road_trip'):
            response = client.get(url)
            assert response.status_code == 200
            assert 'Current acquisition failed' not in response.text
            assert "Couldn't finish adding their tracks" in response.text
            assert 'Save playlist' in response.text and 'Shuffle' in response.text
            assert store.road_trip.get_road_trip_draft(rid) == done
        assert 'road_trip' not in ctx.work.active
        assert ctx.work.wait(5)
    finally:
        ctx.work.close_admission()
        ctx.work.coordinator.shutdown()
        assert ctx.work.coordinator.join(10)


def test_repository_rejects_old_revision_and_deleted_draft(native_sql_calls, store):
    store.accounts.upsert_account('main', None, True)
    rid = _recipe(store)
    store.road_trip.save_road_trip_draft(rid, {'revision': 'new', 'value': 'new'}, 100)
    assert not store.road_trip.replace_road_trip_draft(
        rid, {'revision': 'old', 'value': 'old'}, 200, expected_revision='old')
    assert store.road_trip.get_road_trip_draft(rid)['value'] == 'new'
    store.road_trip.delete_road_trip_draft(rid)
    assert not store.road_trip.replace_road_trip_draft(
        rid, {'revision': 'new'}, 300, expected_revision='new')
    assert store.road_trip.get_road_trip_draft(rid) is None


@pytest.mark.parametrize('replacement', ['build', 'balance', 'delete', 'delete-recipe'])
def test_stale_local_save_does_not_replace_newer_or_deleted_draft(native_sql_calls, store, monkeypatch, replacement):
    from types import SimpleNamespace
    from yt_playlist.core.activity import Activity
    from yt_playlist.composition.road_trip_composition import drafts

    store.accounts.upsert_account('main', None, True)
    _stub_pools(monkeypatch, store)
    rid = _recipe(store)
    workers = []
    owner = drafts(store, now=lambda: 1000, work=Activity(), spawn=workers.append)
    owner.build(rid, object())
    _, saving = owner.for_save(rid)
    if replacement == 'build':
        owner.build(rid, object())
    elif replacement == 'balance':
        recipe = store.road_trip.get_road_trip_recipe(rid)
        owner.save_recipe(rid, recipe['name'], 20, recipe['artists'], recipe['genres'],
            recipe['target_minutes'], familiarity_pct=80, blacklist_genres=recipe.get('blacklist_genres', []),
            client=object())
    else:
        owner.delete(rid, recipe=replacement == 'delete-recipe')
    newer = store.road_trip.get_road_trip_draft(rid)
    created = []
    assert owner.save_playlist(rid, saving, lambda: created.append(True)) is None
    assert not created
    assert store.road_trip.get_road_trip_draft(rid) == newer
    recipe = store.road_trip.get_road_trip_recipe(rid)
    if replacement == 'delete-recipe':
        assert recipe is None
    else:
        assert recipe['last_playlist_id'] is None
    owner.delete(rid)
    for worker in workers:
        worker()
