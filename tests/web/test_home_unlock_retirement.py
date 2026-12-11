"""Every browser reads the same saved completion clock without mutating it."""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from yt_playlist.rec import account_growth
from yt_playlist.rec.growth_access import MAIN_PATH
from yt_playlist.web.routes import home_growth


@pytest.mark.parametrize('age_days', [0, 1, 3, 10])
def test_growth_route_preserves_completion_and_retirement_age(store, age_days):
    now = 20 * 86400
    completed_at = now - age_days * 86400
    store.onboarding_progress.record(completed_at, usable=MAIN_PATH)
    clock = {'now': now}
    ctx = SimpleNamespace(store=store, now_fn=lambda: clock['now'], auth_expired={})
    app = FastAPI()
    app.include_router(home_growth.build(ctx))
    before = store.onboarding_progress.path.read_bytes()
    with TestClient(app) as client:
        for query in ('', '?navigation=true'):
            state = client.get('/home/growth' + query).json()
            assert state['complete']
            assert state['main_unlocks_complete_at'] == completed_at
            assert state['unlock_retired'] is (age_days >= 3)
            assert store.onboarding_progress.path.read_bytes() == before
        clock['now'] += account_growth.MAIN_UNLOCKS_GRACE_S
        assert client.get('/home/growth').json()['unlock_retired']
        store.onboarding_progress.record(clock['now'], facts={'mixes': False, 'recent_ready': False})
        refreshed = client.get('/home/growth').json()
        assert refreshed['unlock_retired']
        assert refreshed['main_unlocks_complete_at'] == completed_at
        assert all(node['unlocked'] for node in refreshed['nodes'] if node['id'] in MAIN_PATH)
