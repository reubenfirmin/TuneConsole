"""Dialog access depends on saved listening, not a newly assembled Home menu."""
import pytest
from fastapi.testclient import TestClient

from tests.home_fixture_support import returning_listener
from yt_playlist.composition import vibes_access_composition
from yt_playlist.rec import account_growth, home_cards
from yt_playlist.library import onboarding_evidence
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('episodes,expected', [(0, False), (1, True), (5, True)])
def test_direct_access_reads_current_saved_usage(store, episodes, expected):
    assert not account_growth.retained_access(store, 'vibes')
    store.rec_proposals.put_proposals('listening_choices', {
        'home_format': {'vibe_episodes': episodes, 'episodes': {'mixes': 2}}}, 1)
    onboarding_evidence.choices(store, 1)
    assert account_growth.retained_access(store, 'vibes') is expected
    with store.read_view() as reader:
        assert account_growth.retained_access(reader, 'vibes') is expected


def test_earned_access_endpoint_skips_growth_radio_and_mixes(file_backed_store, monkeypatch):
    store = file_backed_store
    returning_listener(store, 'vibes')
    app = create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)

    def unexpected(*args, **kwargs):
        pytest.fail('Earned access must not load Home growth, mixes or On Air')

    monkeypatch.setattr(account_growth, 'view', unexpected)
    monkeypatch.setattr(home_cards.HomeCards, 'cards', unexpected)
    monkeypatch.setattr(app.state.ctx.radio, 'bootstrap', unexpected)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        response = client.get('/home/vibes-access')
    assert response.status_code == 200
    assert response.json() == {'allowed': True}


def test_missing_usage_does_not_grant_access(file_backed_store):
    app = create_app(file_backed_store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        response = client.get('/home/vibes-access')
    assert response.status_code == 200
    assert response.json() == {'allowed': False}


@pytest.mark.parametrize('ready', [False, True])
def test_access_reads_only_the_saved_progression(store, monkeypatch, ready):
    if ready:
        store.onboarding_progress.record(1000, used=('tv',), usable=('vibes',))
    monkeypatch.setattr(store, 'read_view', lambda *args, **kwargs: pytest.fail('Access opened a library reader'))
    assert vibes_access_composition.allowed(store, 1000) is ready
