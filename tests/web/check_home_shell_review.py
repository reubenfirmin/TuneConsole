"""Independent HTTP coverage of each deferred Home listening entry point."""
import json

import pytest
from fastapi.testclient import TestClient

from tests.web.check_growth_selection_review import _app
from yt_playlist.controllers.album_menu import AlbumMenu
from yt_playlist.controllers.home_board import HomeBoard
from yt_playlist.controllers.story_preparation import StoryPreparation
from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.rec import home_prepared
from yt_playlist.rec.home_cards import HomeCards


@pytest.mark.parametrize('panel', [
    'directions', 'radio', 'album-choices', 'tv', 'discover', 'rediscover', 'recent',
])
def test_initial_http_shell_defers_every_music_panel(
        file_backed_store, monkeypatch, panel, record_property):
    store = file_backed_store
    store.onboarding_progress.record(999, usable=MAIN_PATH + ('rediscover',),
                                     setup_complete=True)

    def forbidden(*args, **kwargs):
        pytest.fail('Initial Home assembled music before its selected fragment')

    for owner, name in ((HomeCards, 'cards'), (HomeBoard, 'feed'),
                        (HomeBoard, 'discovery_query'), (AlbumMenu, 'selection'),
                        (AlbumMenu, 'query'), (StoryPreparation, 'load'),
                        (home_prepared, 'discovery'), (home_prepared, 'revisit')):
        monkeypatch.setattr(owner, name, forbidden)

    with TestClient(_app(store), base_url='http://localhost') as client:
        response = client.get('/', params={'panel': panel})
        assert response.status_code == 200
        model = response.context
        assert model['home_default_panel'] == panel
        assert model['home_panel_deferred'] is True
        assert model['growth']['vibes_access'] is True
        assert model['radio_bootstrap'] is None
        assert model['album_board'] is None
        assert model['story_board'] is None
        assert 'data-home-skeleton' in response.text
        assert f'panel={panel}&amp;fragment=1' in response.text
        assert 'data-mix-card' not in response.text
        record_property('observed_shell', json.dumps({
            'entry': str(response.request.url), 'status': response.status_code,
            'selected': model['home_default_panel'],
            'deferred': model['home_panel_deferred'],
            'vibes_access': model['growth']['vibes_access'],
            'controlled_earned_progress': True,
            'selector_guards': 'mix/album/story/discovery/revisit denied',
        }))
