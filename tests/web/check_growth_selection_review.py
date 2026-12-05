"""Independent separation of saved growth, navigation and requested music."""
import json
from time import perf_counter

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.home_fixture_support import without_metadata_providers
from yt_playlist.controllers.album_menu import AlbumMenu
from yt_playlist.controllers.growth_readiness import GrowthReadiness
from yt_playlist.controllers.story_preparation import StoryPreparation
from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.rec import home_prepared
from yt_playlist.rec.home_cards import HomeCards
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('without_metadata_providers')


def _app(store):
    identity = store.accounts.upsert_account('main', None, True)
    return create_app(store, lambda: {identity: FakeClient()},
                      now_fn=lambda: 1000.0, background_work=False)


@pytest.mark.parametrize('progress', ['fresh', 'partial', 'complete'])
def test_status_and_navigation_do_not_select_music(
        file_backed_store, monkeypatch, progress, record_property):
    store = file_backed_store
    if progress == 'partial':
        store.onboarding_progress.record(999, usable=('first',),
            facts={'imported': True, 'total': 12, 'processed': 3})
    elif progress == 'complete':
        store.onboarding_progress.record(999, usable=MAIN_PATH + ('rediscover',),
            setup_complete=True, facts={'imported': True, 'total': 12, 'processed': 12})

    def forbidden(*args, **kwargs):
        pytest.fail('Status or navigation assembled a listening feature')

    for owner, name in ((HomeCards, 'cards'), (AlbumMenu, 'selection'),
            (AlbumMenu, 'query'), (StoryPreparation, 'load'),
            (GrowthReadiness, 'foundation'), (GrowthReadiness, 'albums'),
            (home_prepared, 'discovery'), (home_prepared, 'revisit')):
        monkeypatch.setattr(owner, name, forbidden)

    observations = []
    with TestClient(_app(store), base_url='http://localhost') as client:
        for path in ('/home/growth', '/home/vibes-access', '/home/onboard/status',
                     '/home/onboard/progress', '/playlists', '/artists', '/charts',
                     '/taste', '/enrich', '/setup'):
            before = perf_counter()
            response = client.get(path)
            elapsed = perf_counter() - before
            assert response.status_code == 200, (path, response.status_code, response.text[:500])
            assert len(response.content) > 10, path
            if path == '/home/growth':
                growth = response.json()
                assert growth['complete'] == (progress == 'complete')
                assert growth['ready_formats']['mixes'] == (progress == 'complete')
                assert growth['health']['processed'] == {'fresh': 0, 'partial': 3, 'complete': 12}[progress]
            elif path == '/home/vibes-access':
                assert response.json() == {'allowed': progress == 'complete'}
            observations.append({'entry': path, 'status': response.status_code,
                                 'bytes': len(response.content), 'seconds': elapsed})
        # This is an actual initial Home, not a direct helper or an empty response.
        response = client.get('/' if progress == 'fresh' else '/?panel=unlocks')
        assert response.status_code == 200
        assert ('Welcome to TuneConsole' if progress == 'fresh' else 'festival-map') in response.text
        assert 'data-mix-card' not in response.text
        record_property('observed', json.dumps({'progress': progress, 'requests': observations,
            'home_status': response.status_code, 'feature_generation': False}))


def test_explicit_growth_choice_persists_and_rejects_unavailable_changes(file_backed_store, record_property):
    store = file_backed_store
    with TestClient(_app(store), base_url='http://localhost') as client:
        rejected = client.post('/home/growth/format', data={'format': 'albums'})
        assert rejected.status_code == 409
        assert store.settings.get_setting('home_format') is None
        assert not store.onboarding_progress.read()['facts'].get('explicit_home')
        store.onboarding_progress.record(999, usable=MAIN_PATH, setup_complete=True)
        ready = client.get('/home/growth').json()
        assert all(ready['ready_formats'].values())
        saved = client.post('/home/growth/format', data={'format': 'albums'})
        assert saved.status_code == 204, saved.text
        assert store.settings.get_setting('home_format') == 'albums'
        facts = store.onboarding_progress.read()['facts']
        assert facts['home_choice'] == 'albums' and facts['explicit_home'] is True
        invalid = client.post('/home/growth/format', data={'format': 'vibes'})
        assert invalid.status_code == 422
        assert store.settings.get_setting('home_format') == 'albums'
    with TestClient(_app(store), base_url='http://localhost') as client:
        state = client.get('/home/growth').json()
        assert state['home_choice'] == 'albums'
        assert not state['home_choice_available']
        record_property('observed', json.dumps({'entry': 'POST /home/growth/format',
            'unavailable': rejected.status_code, 'saved': saved.status_code,
            'invalid': invalid.status_code, 'served_after_app_restart': state['home_choice']}))


def test_initial_home_does_not_select_default_music(file_backed_store, monkeypatch, record_property):
    store = file_backed_store
    store.onboarding_progress.record(999, usable=MAIN_PATH, setup_complete=True)
    calls = []
    select = HomeCards.cards

    def observe(service, request):
        calls.append({'selector': 'HomeCards.cards', 'at': request.now})
        return select(service, request)

    monkeypatch.setattr(HomeCards, 'cards', observe)
    with TestClient(_app(store), base_url='http://localhost') as client:
        response = client.get('/')
        assert response.status_code == 200
        record_property('observed', json.dumps({'entry': 'GET /', 'status': response.status_code,
            'controlled_earned_progress': True, 'library': 'empty controlled catalog',
            'selectors_called': calls}))
        assert not calls, 'Initial Home selected default music before an explicit feature request'
