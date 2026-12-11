from contextlib import contextmanager
import json
from unittest.mock import Mock, create_autospec

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.artists import Artists
from yt_playlist.controllers.road_trip import RoadTrips
from yt_playlist.core.collection_files import RecoveryFiles
from yt_playlist.repos.road_trip import RoadTripRepo

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.fixture
def trips():
    repository = create_autospec(RoadTripRepo, instance=True, spec_set=True)
    writing = False

    @contextmanager
    def transaction():
        nonlocal writing
        assert not writing
        writing = True
        try:
            yield
        finally:
            writing = False

    @contextmanager
    def retained():
        assert not writing
        yield

    def publish(*args, **kwargs):
        assert not writing, 'Draft file publication must run outside the SQL transaction'
        return 'file', 'digest', 50

    def read(*args, **kwargs):
        assert not writing
        return {'revision':'untrusted-file-revision', 'picks':['stale'], 'banned':['stale'], 'pool':[]}

    repository.transaction.side_effect = transaction
    repository.artist_candidates.return_value = set()
    repository.genre_candidates.return_value = set()
    repository.genre_key_exists.return_value = False
    repository.draft_owner.return_value = None
    repository.master_account.return_value = 4
    repository.captured_video.return_value = (10, 20)
    repository.save_draft.return_value = True
    repository.reserve_draft_file.return_value = 41
    files = create_autospec(RecoveryFiles, instance=True, spec_set=True)
    files.retained.side_effect = retained
    files.publish_reserved.side_effect = publish
    files.read.side_effect = read
    files.describe.return_value = ('digest', 50)
    return RoadTrips(repository, files, create_autospec(Artists, instance=True, spec_set=True))


def test_catalog_rekey_preserves_exact_draft_selections_and_compares_the_current_revision(trips):
    trips.repository.draft_updated_ats.return_value = {3: 10}
    trips.repository.draft_facts.return_value = {'recipe_id': 3,
        'row': {'id': 'draft', 'revision': 'current', 'recovery_filename': 'file', 'recovery_digest': 'digest', 'recovery_bytes': 5},
        'selections': [('picked', 'old')]}
    trips.recovery.read.side_effect = None
    trips.recovery.read.return_value = {'revision': 'stale-file', 'pool': [{'key': 'old', 'video_id': 'old'}]}
    trips.repository.rekey_draft_reference.return_value = True
    trips.rekey_recordings({'old': 'new'})
    file_id, kind, identity, payload = trips.recovery.publish_reserved.call_args.args
    assert file_id == 41
    assert (kind, identity) == ('road-trip-draft', 'draft')
    assert payload['pool'][0]['key'] == 'new' and payload['pool'][0]['video_id'] == 'old'
    assert 'picks' not in payload and 'banned' not in payload
    trips.repository.rekey_draft_reference.assert_called_once_with(
        'draft', 'current', payload['revision'], ('file', 'digest', 50), file_id=41)
    trips.repository.save_draft.assert_not_called()
    trips.repository.captured_video.assert_not_called()


def test_catalog_rekey_does_not_publish_a_reference_after_file_failure(trips):
    trips.repository.draft_updated_ats.return_value = {3: 10}
    trips.repository.draft_facts.return_value = {'recipe_id': 3,
        'row': {'id': 'draft', 'revision': 'current', 'recovery_filename': 'file', 'recovery_digest': 'digest', 'recovery_bytes': 5},
        'selections': []}
    trips.recovery.publish_reserved.side_effect = OSError('full')
    with pytest.raises(OSError, match='full'):
        trips.rekey_recordings({'old': 'new'})
    trips.repository.rekey_draft_reference.assert_not_called()


def save_recipe(trips, **kwargs):
    return trips.save_road_trip_recipe(None, 'Trip', kwargs.pop('own_pct', 50), kwargs.pop('artists', []),
        kwargs.pop('genres', []), kwargs.pop('minutes', 60), kwargs.pop('now', 100), **kwargs)


@pytest.mark.parametrize('values', [
    {'own_pct':True}, {'own_pct':101}, {'familiarity_pct':-1}, {'minutes':14},
    {'minutes':721}, {'minutes':60.0}, {'now':float('inf')}, {'now':float('nan')},
])
def test_recipe_contract_rejects_invalid_controls_before_any_write(trips, values):
    with pytest.raises(ValueError):
        save_recipe(trips, **values)
    trips.repository.transaction.assert_not_called()
    trips.repository.save_recipe.assert_not_called()


def test_same_name_artist_candidates_remain_unresolved(trips):
    trips.repository.artist_candidates.side_effect = [{1, 2}, {3}]
    save_recipe(trips, artists=['Ambiguous', '@artist:3'])
    assert trips.repository.save_recipe.call_args.kwargs['selections'] == {
        'artists': [{'position': 0, 'artist_id': None, 'label': 'Ambiguous',
                     'reason': 'unknown_or_ambiguous_artist'},
                    {'position': 1, 'artist_id': 3, 'label': '@artist:3'}],
        'genres': []}


def test_aliases_of_the_same_artist_cannot_be_selected_twice(trips):
    trips.repository.artist_candidates.return_value = {3}
    with pytest.raises(ValueError, match='same artist twice'):
        save_recipe(trips, artists=['Name', '@artist:3'])
    trips.repository.save_recipe.assert_not_called()


def test_custom_genre_is_shared_across_roles_but_order_and_role_stay_explicit(trips):
    save_recipe(trips, genres=['New genre'], blacklist_genres=['NEW GENRE'])
    trips.repository.insert_custom_genre.assert_called_once_with('new genre', 'New genre')
    assert trips.repository.save_recipe.call_args.kwargs['selections']['genres'] == [
        {'genre_key': 'new genre', 'role': 'include', 'position': 0, 'label': 'New genre'},
        {'genre_key': 'new genre', 'role': 'exclude', 'position': 0, 'label': 'NEW GENRE'}]


@pytest.mark.parametrize('choices', [{1, 2}, set()])
def test_ambiguous_or_repeated_genre_cannot_modify_the_recipe(trips, choices):
    trips.repository.genre_candidates.return_value = choices
    with pytest.raises(ValueError, match='Ambiguous genre|same genre twice'):
        save_recipe(trips, genres=['New', 'NEW'])
    trips.repository.save_recipe.assert_not_called()
    trips.repository.insert_custom_genre.assert_not_called()


def test_draft_publishes_recovery_after_admission_then_supplies_exact_ordered_references(trips):
    state = {'revision':'next', 'building':True, 'picks':['video'], 'banned':['video'],
             'pool':[{'video_id':'video', 'title':'Old'}],
             'picked':[{'video_id':'video', 'title':'Captured', 'artist':'Credit'}]}
    trips.save_road_trip_draft(2, state, 100)
    trips.repository.captured_video.assert_called_once_with('video', identity_key='@unresolved-video:video',
        title='Captured', artist='Credit', now=100)
    args = trips.repository.save_draft.call_args.args
    assert args[0] == 2 and args[2:6] == (4, 'next', 'building', ('file', 'digest', 50))
    assert args[6] == [('picked', 'video'), ('excluded', 'video')]
    published = trips.recovery.publish_reserved.call_args.args
    assert published[:3] == (41, 'road-trip-draft', args[1])
    assert 'picks' not in published[3] and 'banned' not in published[3]
    assert state['picks'] == ['video'] and state['banned'] == ['video']


@pytest.mark.parametrize('state', [{'picks':[]}, {'revision':''}, {'revision':'r', 'picks':[None]}])
def test_invalid_native_draft_cannot_create_an_identity_or_file(trips, state):
    with pytest.raises(ValueError):
        trips.save_road_trip_draft(2, state, 100)
    trips.repository.captured_video.assert_not_called()
    trips.recovery.publish_reserved.assert_not_called()


@pytest.mark.parametrize('state', [{'revision':'next', 'picks':['video']}, {'picks':[None]}])
def test_stale_worker_cannot_admit_videos_or_publish_a_file(trips, state):
    trips.repository.draft_owner.return_value = {'id':'owner', 'account_id':4, 'revision':'newer'}
    assert not trips.replace_road_trip_draft(2, state, 100, expected_revision='old')
    trips.repository.captured_video.assert_not_called()
    trips.recovery.publish_reserved.assert_not_called()


def test_changed_revision_during_file_write_is_rejected_by_the_final_sql_comparison(trips):
    trips.repository.draft_owner.return_value = {'id':'owner', 'account_id':4, 'revision':'old'}
    trips.repository.save_draft.return_value = False
    assert not trips.replace_road_trip_draft(2, {'revision':'next'}, 100, expected_revision='old')
    assert trips.repository.save_draft.call_args.kwargs == {'file_id':41, 'expected_revision':'old', 'conditional':True}
    trips.recovery.publish_reserved.assert_called_once()


def test_failed_file_write_cannot_replace_the_durable_draft(trips):
    trips.recovery.publish_reserved.side_effect = OSError('controlled file failure')
    with pytest.raises(OSError, match='controlled file failure'):
        trips.save_road_trip_draft(2, {'revision':'next'}, 100)
    trips.repository.save_draft.assert_not_called()


def test_existing_unknown_author_is_retained_without_choosing_a_new_account(trips):
    trips.repository.draft_owner.return_value = {'id':'owner', 'account_id':None, 'revision':'old'}
    trips.save_road_trip_draft(2, {'revision':'next'}, 100)
    trips.repository.master_account.assert_not_called()
    assert trips.repository.save_draft.call_args.args[2] is None


def test_new_draft_can_be_saved_without_a_connected_account(trips):
    trips.repository.master_account.return_value = None
    trips.save_road_trip_draft(2, {'revision':'next'}, 100)
    assert trips.repository.save_draft.call_args.args[2] is None
    assert trips.repository.save_draft.call_args.args[3:6] == ('next', 'ready', ('file', 'digest', 50))
    trips.recovery.publish_reserved.assert_called_once()


def test_sql_choices_and_revision_override_recovery_contents(trips):
    trips.repository.draft_facts.return_value = {'recipe_id':2, 'row':{
        'id':'owner', 'revision':'sql', 'recovery_filename':'file', 'recovery_digest':'digest', 'recovery_bytes':50},
        'selections':[('excluded','b'), ('picked','a')]}
    assert trips.latest_road_trip_draft() == {
        'recipe_id':2, 'state':{'revision':'sql', 'picks':['a'], 'banned':['b'], 'pool':[]}}


def test_missing_draft_is_not_recreated_by_a_conditional_replacement(trips):
    trips.repository.draft_owner.return_value = None
    assert not trips.replace_road_trip_draft(2, {'revision':'next'}, 100, expected_revision='old')
    trips.repository.reserve_draft_file.assert_not_called()
