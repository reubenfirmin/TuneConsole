"""Home policy and effect boundaries can be exercised without an HTTP request."""
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.conftest import seed_catalog_track
from tests.repository_mock_support import no_database, transient_repository_store
from tests.store_fixture_support import bounded_consumer_schema
from yt_playlist.rec import home_cards, measurement, mode_surfaces, stored_home


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """Home policy tests do not construct the web application."""


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema(()) as schema:
        yield schema


class Jobs:
    def __init__(self):
        self.admitted = []

    def latest(self, kind, parameters):
        return None

    def start(self, kind, parameters, excluded):
        self.admitted.append((kind, parameters, excluded))
        return SimpleNamespace(kind=kind, parameters=parameters, exclude_keys=excluded,
                               done=False, error=None, events=[])


def service(store):
    return home_cards.HomeCards(store, Jobs(), logging.getLogger(__name__))


def proto(lane="wheelhouse"):
    return {"lane": lane, "label": "Mix", "tracks": [{"key": "a|b", "title": "A", "artist": "B"}],
            "recipe": {}}


@pytest.fixture
def home_store(no_database):
    connection = Mock()
    connection.execute.return_value.fetchall.return_value = []
    return transient_repository_store(
        values={'conn': connection},
        rec_ledger={'card_views': 0},
        rec_proposals={'group_checkpoint': None},
        taste_groups={'head_generation': None},
        recommendations={'head': None, 'framing': None, 'home_genre_candidates': [],
                         'complete_candidates': ({}, {})},
        rec_query={'artist_genre_years': {}, 'artist_genre_years_for': {}, 'track_genres_and_decades': ({}, {}),
                   'genre_play_distribution': {}, 'era_play_distribution': {}},
        musical_profiles={'by_keys': {}},
        modes={'log_impressions': None},
        discovery={'mark_offered': None},
    )


def test_empty_menu_has_four_buildable_slots_and_does_not_admit_work(home_store):
    home = service(home_store)
    result = home.cards(home_cards.CardsRequest(1000))
    assert result.protos == []
    assert [slot["pool"]["lane"] for slot in result.slots] == ["wheelhouse", "explore", "fresh", "comfort"]
    assert all(not slot["pool"]["building"] for slot in result.slots)
    assert home.jobs.admitted == []


def test_other_genre_fallback_returns_usable_mix_without_track_exposure(home_store, monkeypatch):
    request = {"epoch": 0, "avoid_genres": ["jazz"]}
    home_store.rec_proposals.get_proposals.side_effect = (
        lambda key: request if key == 'home_genre_request' else {})
    home = service(home_store)
    searches = []

    def candidates(store, now, **filters):
        searches.append(filters)
        return [] if filters.get('avoid') else [proto()]

    monkeypatch.setattr(stored_home, "unmodeled_cards", candidates)
    no_track_exposure = Mock(side_effect=AssertionError("A mix menu does not expose its individual tracks"))
    monkeypatch.setattr(measurement, "record_offers", no_track_exposure)
    home_store.discovery.mark_offered.side_effect = AssertionError("No tracks were served")
    version_policy = {'confirmed_memberships': {'a|b': ['work']}, 'destination_recordings': [],
                      'membership_revision': '7'}
    result = home.cards(home_cards.CardsRequest(1000, version_policy=version_policy))
    assert "usual mixes" in result.genre_warning
    assert any(search.get("avoid") == {"jazz"} for search in searches)
    assert [track['key'] for track in result.protos[0]['tracks']] == ['a|b']
    assert result.protos[0]['recipe']['version_policy'] == version_policy
    from yt_playlist.controllers.home_preparation import menu_values
    prepared = menu_values(result)
    assert prepared['protos'][0]['recipe']['version_policy'] == version_policy
    prepared['protos'][0]['recipe']['version_policy']['confirmed_memberships'].clear()
    assert version_policy['confirmed_memberships'] == {'a|b': ['work']}
    no_track_exposure.assert_not_called()
    home_store.discovery.mark_offered.assert_not_called()
    assert home.jobs.admitted == []


def test_chosen_genres_reach_ranker_and_stay_on_final_recipe(home_store, monkeypatch):
    request = {"epoch": 0, "include_genres": ["jazz"]}
    home_store.rec_proposals.get_proposals.side_effect = (
        lambda key: request if key == 'home_genre_request' else {})
    home = service(home_store)
    calls = []

    def assemble(store, now, epoch, groups, include, avoid, batch):
        filters = {'include': include, 'avoid': avoid}
        calls.append((now, epoch, filters))
        return {'cards': [{**proto(), 'mode_id': None, 'ranker': 'musical-group', 'group_id': 'group'}]}

    monkeypatch.setattr(home_cards, "_group_cards", assemble)
    monkeypatch.setattr(home_cards, "_order_by_journey", lambda store, tracks, journey, seed, data=None: tracks)
    result = home.cards(home_cards.CardsRequest(1000))
    assert calls == [(1000, 0, {"include": {"jazz"}, "avoid": set()})]
    assert result.requested_genres == ["jazz"]
    assert result.protos[0]["recipe"]["genre_request"] == {"kind": "chosen_genres", "include": ["jazz"]}
    assert result.protos[0]["recipe"]["ranker"] == "musical-group"
    assert result.protos[0]["recipe"]["group_id"] == "group"
    home_store.modes.log_impressions.assert_not_called()


def test_home_reuses_group_selection_until_recording_version_inputs_change(home_store, monkeypatch):
    home = service(home_store)
    home.selection_data = {'preparation': {'checkpoint': ('prepared-groups',)}}
    cached = {}

    def memoized_read(key, select):
        if key not in cached:
            cached[key] = select()
        return cached[key]

    home_store.memoized_read.side_effect = memoized_read
    rank = Mock(return_value=None)
    monkeypatch.setattr(home_cards, '_group_cards', rank)
    versions = {'confirmed_memberships': {}, 'destination_recordings': [],
                'membership_revision': '1'}

    def load_menu():
        return home.cards(home_cards.CardsRequest(1000, version_policy=dict(versions)))

    load_menu()
    load_menu()
    assert rank.call_count == 1
    versions['membership_revision'] = '2'
    versions['confirmed_memberships'] = {'a|b': ['work'], 'a edit|b': ['work']}
    load_menu()
    load_menu()
    assert rank.call_count == 2
    assert rank.call_args.kwargs['version_policy']['confirmed_memberships'] == versions['confirmed_memberships']
    versions['membership_revision'] = '3'
    versions['confirmed_memberships'] = {}
    load_menu()
    load_menu()
    assert rank.call_count == 3
    assert rank.call_args.kwargs['version_policy']['membership_revision'] == '3'


def test_pool_failure_and_polling_do_not_admit_jobs_or_record_offers(home_store):
    home = service(home_store)
    parameters = {"include_genres": [], "avoid_genres": []}
    job = home.start_pool("fresh_pool", parameters, [])
    assert home.jobs.admitted == [("fresh_pool", parameters, [])]
    assert home.pool(job, 1000, "/home/fresh-pool/1").pool["building"]
    job.done, job.error = True, "Provider unavailable"
    result = home.pool(job, 1000, "/home/fresh-pool/1")
    assert result.proto is None
    assert result.pool["message"] == "Fresh mix not completed. You can try again."
    assert job.error == "Provider unavailable"
    assert not result.pool["building"]
    assert len(home.jobs.admitted) == 1
    home_store.discovery.mark_offered.assert_not_called()


def test_catalog_excludes_only_displayed_wheelhouse_tracks(store, monkeypatch):
    # Two complete 12-track menus plus an undisplayed candidate distinguish
    # displayed-track exclusion from excluding the whole wheelhouse pool.
    for i in range(25):
        title, artist = f"Song {i}", f"Artist {i}"
        seed_catalog_track(store, f'song {i}|artist {i}', title, artist, video_id=f'v{i}')
    shared = [{'key': f'song {i}|artist {i}'} for i in range(25)]
    with store.read_snapshot() as snapshot:
        assert mode_surfaces._publish_typed_bundles(store, snapshot,
            {'all': {'wheelhouse': shared, 'explore': shared}, '_meta': {'unmodeled': True}},
            [], {}, 999)

    result = service(store).cards(home_cards.CardsRequest(1000))
    by_lane = {p["lane"]: p["tracks"] for p in result.protos}

    wheelhouse = {t['key'] for t in by_lane["wheelhouse"]}
    catalog = {t['key'] for t in by_lane["explore"]}
    assert len(wheelhouse) == len(catalog) == 12
    assert wheelhouse.isdisjoint(catalog)
