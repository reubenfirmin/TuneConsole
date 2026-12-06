"""Exercise Road Trip's actual recipe and background-draft HTTP paths."""
from contextlib import contextmanager
import json
from threading import Event, get_ident
import traceback

from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient, _track
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import BACKGROUND, require_compute_phase
from yt_playlist.rec import road_trip, road_trip_candidates
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('entry', ['save-recipe', 'build-hit', 'build-miss', 'build-own-facts'])
def test_normal_road_trip_recipe_and_background_draft(
        file_backed_store, monkeypatch, record_property, caplog, entry):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.artists.ensure_artist('Passenger artist')
    for index in range(12):
        track = store.tracks.upsert_track(f'mine-{index}', f'Mine {index}',
            f'Library artist {index}', duration_s=300, available=True)
        store.tracks.set_track_genre(track, 'Rock')
        if entry != 'build-own-facts' or index >= 4:
            store.tracks.set_track_year(track, 2000)
    store.tracks.observe_track('outside', 'Catalog only', 'Outside artist', duration_s=300)
    initial_library = store.rec_query.library_songs()
    missing_years = {row['video_id'] for row in initial_library if not row['year']}
    assert missing_years == ({f'mine-{index}' for index in range(4)}
                             if entry == 'build-own-facts' else set())
    record_property('initial_library_years', {row['video_id']: row['year'] for row in initial_library})
    turns, providers, publications, transactions = [], [], [], []
    active_work = [None]
    found = entry != 'build-miss'
    recipe_id = (store.road_trip.save_road_trip_recipe(None, 'Review trip', 50,
        ['Passenger artist'], [], 30, 999.) if entry != 'save-recipe' else None)

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                active_work[0].coordinator.current, get_ident())

    class Provider(FakeClient):
        def search(self, query, filter='songs', **kwargs):
            require_compute_phase()
            providers.append((*phase('artist search'), store.conn.in_transaction))
            assert query == 'Passenger artist' and filter == 'artists'
            return [{'artist': query, 'browseId': 'UCpassenger'}]

        def get_artist(self, browse_id):
            require_compute_phase()
            providers.append((*phase('artist page'), store.conn.in_transaction))
            assert browse_id == 'UCpassenger'
            return {'songs': {'results': [
                _track(f'theirs-{index}', f'Passenger {index}', 'Passenger artist', 300)
                for index in range(8)] if found else []}}

    def facts(title, artist, **kwargs):
        require_compute_phase()
        providers.append((*phase('metadata reply'), store.conn.in_transaction))
        return {'duration': 300, 'year': 2000, 'popularity': 500}

    monkeypatch.setattr(road_trip_candidates.deezer, 'lookup', facts)
    app = create_app(store, lambda: {account: Provider()}, now_fn=lambda: 1000., background_work=False)
    work = app.state.ctx.work
    active_work[0] = work
    finished = Event()
    run_worker, finalize = work.run_worker, work.coordinator.finalize
    transaction = store.road_trip.repository.transaction

    def observed_run(job, target, *args, **kwargs):
        def execute(*values, **options):
            turns.append(phase(str(job)))
            try:
                return target(*values, **options)
            finally:
                finished.set()
        return run_worker(job, execute, *args, **kwargs)

    def observed_finalize(callback, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
            return callback(*values, **options)
        return finalize(publish, *args, **kwargs)

    @contextmanager
    def observed_transaction():
        observation = {'phase': phase('Road Trip transaction')}
        transactions.append(observation)
        try:
            with transaction():
                yield
        except Exception:
            observation['exception'] = traceback.format_exc()
            raise

    monkeypatch.setattr(work, 'run_worker', observed_run)
    monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
    monkeypatch.setattr(store.road_trip.repository, 'transaction', observed_transaction)
    with TestClient(app, base_url='http://localhost', raise_server_exceptions=False) as http:
        response = (http.post('/road_trip/recipes', data={
            'name': 'Review trip', 'own_pct': '50', 'familiarity_pct': '50',
            'artists': json.dumps(['Passenger artist']), 'genres': '[]',
            'blacklist_genres': '[]', 'target_minutes': '30'})
            if entry == 'save-recipe' else http.post(f'/road_trip/recipes/{recipe_id}/build'))
        record_property('entry_point', entry)
        record_property('initial_http_status', response.status_code)
        record_property('initial_http_body', response.text if response.status_code != 200 else 'Rendered Road Trip body')
        record_property('initial_transactions', transactions.copy())
        record_property('saved_recipes', store.road_trip.list_road_trip_recipes())
        assert response.status_code == 200, response.text
        if entry == 'save-recipe':
            recipes = store.road_trip.list_road_trip_recipes()
            assert len(recipes) == 1 and recipes[0]['name'] == 'Review trip'
            return
        assert finished.wait(15), 'Normal Road Trip worker did not finish'
        assert work.wait(5), 'Road Trip activity did not drain'
        work.coordinator.call(lambda: None, priority=BACKGROUND)
        state = store.road_trip.get_road_trip_draft(recipe_id)
        picked = road_trip.draft_tracks(state)
        progress = http.get(f'/road_trip/draft/{recipe_id}/progress')
        errors = [(row.getMessage(), ''.join(traceback.format_exception(*row.exc_info)))
                  for row in caplog.records if row.exc_info and row.levelno >= 30]
        record_property('provider_found', found)
        record_property('saved_build_state', {key: state.get(key) for key in (
            'building', 'pending', 'done_inputs', 'build_error', 'generation', 'revision')})
        record_property('saved_own_facts', state.get('own_facts'))
        record_property('picked_tracks', picked)
        record_property('progress_http_status', progress.status_code)
        record_property('normal_turns', turns)
        record_property('provider_phases', providers)
        record_property('explicit_publications', publications)
        record_property('transactions', transactions)
        record_property('worker_exceptions', errors)
        assert turns and all(row[1:3] == (1, True) for row in turns)
        assert providers and all(row[1:3] == (1, True) and row[4] is False for row in providers)
        assert publications and all(row[1:3] == (0, True) for row in publications)
        assert not errors, errors
        assert state and not state['building'] and not state['pending'] and not state['build_error']
        assert picked and any(row['video_id'].startswith('mine-') for row in picked)
        assert any(row['video_id'].startswith('theirs-') for row in picked) is found
        if entry == 'build-own-facts':
            assert not state['own_facts_left']
            assert all(state['own_facts'][f'mine-{index}']['year'] == 2000 for index in range(4))
        assert all(row['video_id'] != 'outside' for row in picked)
        assert progress.status_code == 200 and 'Review trip' in progress.text
        for row in picked:
            assert row['title'] in progress.text
        reopened = Store.open_current(store._db_path)
        try:
            assert reopened.road_trip.get_road_trip_draft(recipe_id) == state
            record_property('reopened_draft_exact', True)
        finally:
            reopened.conn.close()
