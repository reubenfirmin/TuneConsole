"""Shared snapshot inputs must let bounded Home preparation make useful progress."""
import pytest

from tests.recommendation_support import publish_bundles
from tests.recommendation_support import seed_bundle_subjects
from tests.home_prepared_support import publication_inputs
from tests.rec.test_home_prepared import (cached_menu_schema,
                                         menu_publication_store as store)
from yt_playlist.rec import (discover, embedding_vectors as embed, home_prepared,
                             mode_surfaces, surfaces, transient)


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """Preparation snapshots do not start the application web workers."""


@pytest.fixture(autouse=True)
def independent_history_summaries(monkeypatch):
    # History summary preparation has its own checkpoint/recovery owners in
    # test_maintenance_logging. These cases inspect discovery and mix inputs.
    monkeypatch.setattr(home_prepared, 'prepare_revisit', lambda *args: None)


def candidate_inputs(store, *, genres=('Jazz', 'Techno'), lanes=mode_surfaces.CARD_SURFACES):
    """Actual genres with a shallow candidate page, without fitted models.

    These cases own snapshot reuse and the refusal to rebuild source models.
    Four candidates per genre/lane retain real selection, PPR counterfactuals,
    suppression and metadata resolution without 192 prepared profiles.
    """
    from tests.test_home_other_genres import genre_bundles

    bundles = genre_bundles(store, genres=genres, tracks_per_lane=4)
    for mode, pools in bundles.items():
        if not mode.startswith('_'):
            for lane in list(pools):
                if lane not in lanes:
                    del pools[lane]
    seed_bundle_subjects(store, bundles)
    return bundles


def test_each_preparation_snapshot_reuses_listening_signals_for_all_discovery_families(
        store, monkeypatch):
    # Candidate ranking is below this snapshot-sharing check. Retain real
    # discovery selection and publication without preparing 192 profiles and
    # twelve independently ranked menus first.
    publication_inputs(store, monkeypatch)
    for index, genre in enumerate(('House', 'Techno', 'Jazz', 'Ambient', 'Trance', 'Classical')):
        store.discovery.upsert_discovered_artist(f'New {index}', 0.5, [], [], None, 1, genre=genre)
        store.discovery.upsert_discovered_album(f'new-{index}', f'New {index}', 'New album',
                                                '2026', None, 1, genre=genre)
    calls, original = [], transient.facet_leans

    def counted(reader, now):
        calls.append(reader)
        return original(reader, now)

    monkeypatch.setattr(transient, 'facet_leans', counted)
    assert home_prepared.prepare_discovery(store, 1000) is not None
    payload = home_prepared.load_discovery(store)
    assert payload is not None
    assert len(payload['discovery_artists']) == len(payload['discovery_albums']) == 6
    # Discovery publishes independently before mix assembly, so it owns its own
    # bounded snapshot. Both discovery families still share that snapshot's signals.
    assert len(calls) == 1
    assert all(reader.conn is not store.conn for reader in calls)


@pytest.mark.parametrize('leans', [{}, {'genre:house': 0.8, 'genre:ambient': -0.7}])
def test_shared_discovery_signals_preserve_selection_and_mutes(store, monkeypatch, leans):
    for index, genre in enumerate(('House', 'Techno', 'Jazz', 'Ambient', 'Trance', '')):
        store.discovery.upsert_discovered_artist(f'New {index}', 0.5, [], [], None, 1, genre=genre)
        store.discovery.upsert_discovered_album(f'new-{index}', f'New {index}', f'New album {index}',
                                                '2026' if index % 2 else '2000', None, 1, genre=genre)
    store.rec_model.set_weight('genre:techno', 0, lo=0)
    store.rec_model.set_weight('genre:house', 1.4, now=1000)
    store.rec_model.set_lean('genre:ambient', 1.5, now=1000)
    monkeypatch.setattr(transient, 'facet_leans', lambda *args: leans)
    expected_albums = discover.pick_discovered_albums(store, 5, 1000)
    expected_artists = discover.pick_discovered_artists(store, 5, 1000)

    def forbidden(*args):
        raise AssertionError('The snapshot already captured listening signals')

    monkeypatch.setattr(transient, 'facet_leans', forbidden)
    assert discover.pick_discovered_albums(store, 5, 1000, facet_leans=leans) == expected_albums
    assert discover.pick_discovered_artists(store, 5, 1000, facet_leans=leans) == expected_artists
    assert all(item['genre'] != 'Techno' for item in expected_albums + expected_artists)


@pytest.mark.parametrize('missing_bundles', [False, True])
def test_live_home_does_not_rebuild_missing_or_shallow_ranks(store, monkeypatch, missing_bundles):
    from tests.home_fixture_support import service
    from yt_playlist.rec.home_cards import CardsRequest

    bundles = candidate_inputs(store, genres=('Jazz',))
    bundles['_meta']['full_pools'] = False
    if not missing_bundles:
        publish_bundles(store, bundles, 1)

    def forbidden(*args, **kwargs):
        raise AssertionError('Home must consume candidate ranks without rebuilding source models')

    monkeypatch.setattr(embed, 'load_content_vectors', forbidden)
    monkeypatch.setattr(surfaces, 'for_you', forbidden)
    monkeypatch.setattr(surfaces, 'explore_for_you', forbidden)
    result = service(store).cards(CardsRequest(1000, record=False))
    assert bool(result.protos) is not missing_bundles
    assert store.rec_proposals.get_proposals('home_prepared') is None
