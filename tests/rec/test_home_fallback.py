"""Home serves saved candidate ranks before the first musical groups are ready."""

from tests.derived_rating_support import seed_dislike
from tests.home_fixture_support import service
from yt_playlist.rec import surfaces, mode_inputs as mode_surfaces
from yt_playlist.composition import mode_composition
from yt_playlist.rec.home_cards import CardsRequest


def test_initial_library_uses_ranked_fallback_and_current_feedback(store, monkeypatch):
    for index in range(24):
        store.tracks.upsert_track(f'import-{index}', f'Song {index}', f'Artist {index}')
    bundles = mode_composition.prepare_bundles(store, 1000)
    assert bundles['all']['explore'] and not store.taste_groups.head()

    def forbidden(*args, **kwargs):
        raise AssertionError('Home attempted foreground ranking')

    monkeypatch.setattr(surfaces, 'for_you', forbidden)
    monkeypatch.setattr(surfaces, 'explore_for_you', forbidden)
    first = service(store).cards(CardsRequest(1001, record=False)).protos
    catalog = next(proto for proto in first if proto['lane'] == 'explore')
    assert len(catalog['tracks']) >= 4

    disliked = catalog['tracks'][0]['key']
    seed_dislike(store, disliked, until=None, now=1002)
    refreshed = service(store).cards(CardsRequest(1002, record=False)).protos
    assert refreshed
    assert all(disliked != track['key'] for proto in refreshed for track in proto['tracks'])
