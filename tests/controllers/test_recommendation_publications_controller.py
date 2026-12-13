"""Publication projection and ordering checks without a database."""
from unittest.mock import Mock

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.recommendation_publications import RecommendationPublications
from yt_playlist.repos.recommendation_publications import RecommendationPublicationsRepo

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.fixture
def publications():
    service = RecommendationPublications(Mock(spec=RecommendationPublicationsRepo), Mock(), Mock())
    service.query.group_candidates.return_value = {}
    service.query.artist_memberships.return_value = {}
    service.query.years_for.return_value = {}
    service.discovery.candidate_tracks_by_keys.return_value = {}
    service.repository.candidate_details.return_value = {}
    service.repository.candidate_play_counts.return_value = {}
    service.repository.explanations.return_value = {}
    return service


def row(key, rank=0):
    return {'key': key, 'rank': rank, 'recording_id': rank + 1, 'score': .5}


def test_missing_video_advances_cursor_before_hydration(publications):
    publications.repository.candidate_rows.return_value = [
        ('all', 'fresh', {'id': 8, 'eligible_count': 3}, [row('missing', 1)])]
    page = publications.candidate_page('home', 'all', 'fresh', after=0, limit=1, include_display=False)
    assert page == {'after': 1, 'exhausted': False, 'tracks': []}
    publications.repository.explanations.assert_not_called()


def test_overlapping_pages_share_catalog_reads_and_keep_separate_attribution(publications):
    publications.repository.candidate_rows.return_value = [
        ('all', 'fresh', {'id': 8, 'eligible_count': 1}, [row('one')]),
        ('rock', 'wheelhouse', {'id': 9, 'eligible_count': 1}, [row('one')])]
    publications.query.group_candidates.return_value = {'one': {'video_id': 'video', 'title': 'Current'}}
    publications.discovery.candidate_tracks_by_keys.return_value = {'one': {'video_id': 'other'}}
    publications.repository.candidate_details.return_value = {'video': {'duration': 123}}
    publications.repository.candidate_play_counts.return_value = {'one': 3}
    publications.query.years_for.return_value = {'one': '2001-09'}
    publications.repository.explanations.return_value = {(8, 1): ('First', 'owned')}
    pages = publications.candidate_pages('home', [('all', 'fresh', -1), ('rock', 'wheelhouse', -1)])
    publications.query.group_candidates.assert_called_once_with(['one'])
    publications.repository.candidate_details.assert_called_once_with(['video'])
    first, second = [page['tracks'][0] for page in pages]
    assert (first['video_id'], first['year'], first['duration'], first['plays'], first['_radio_fresh']) == (
        'video', 2001, 123, 3, False)
    assert (first['reason'], first['lane'], second['reason'], second['lane']) == ('First', 'owned', '', 'wheelhouse')
    assert first['serving_context']['recommendation_pool_id'] == 8
    assert second['serving_context']['recommendation_pool_id'] == 9


def test_private_planning_cache_ends_on_success_and_failure(publications):
    publications.discovery.candidate_tracks_by_keys.return_value = {'one': {'video_id': 'first', 'year': 'unknown'}}
    with pytest.raises(RuntimeError), publications.planning_read():
        assert publications._candidate_facts(['one'])['one']['year'] is None
        publications.discovery.candidate_tracks_by_keys.return_value = {'one': {'video_id': 'next'}}
        assert publications._candidate_facts(['one'])['one']['video_id'] == 'first'
        raise RuntimeError('cancelled planning')
    with publications.planning_read():
        assert publications._candidate_facts(['one'])['one']['video_id'] == 'next'
    assert publications._facts_cache is None
    assert publications.discovery.candidate_tracks_by_keys.call_count == 2


def test_cached_missing_candidate_is_rechecked_in_next_pass(publications):
    with publications.planning_read():
        assert publications._candidate_facts(['one']) == {'one': None}
        assert publications._candidate_facts(['one']) == {'one': None}
    publications.discovery.candidate_tracks_by_keys.assert_called_once_with(['one'])
    publications.discovery.candidate_tracks_by_keys.return_value = {'one': {'video_id': 'new', 'year': '２０１２'}}
    assert publications._candidate_facts(['one'])['one']['year'] is None


def test_metadata_cursor_covers_missing_recordings(publications):
    publications.repository.recording_metadata_rows.return_value = [
        {'id': 5, 'identity_key': 'missing'}, {'id': 8, 'identity_key': 'new'}]
    publications.query.group_candidates.return_value = {}
    publications.query.artist_memberships.return_value = {'new': {21, 12}}
    publications.discovery.discovered_tracks_by_keys.return_value = {'new': {'video_id': 'video'}}
    page = publications.recording_metadata_page('home', after=2, limit=2)
    assert page['after'] == 8 and not page['exhausted']
    assert page['tracks'] == [{'key': 'new', 'recording_id': 8, 'video_id': 'video',
                              'artist_ids': [12, 21]}]
    publications.query.artist_memberships.assert_called_once_with(['new'])
    publications.discovery.discovered_tracks_by_keys.assert_called_once_with(['missing', 'new'], available_only=True)


def test_empty_metadata_page_does_not_query_catalog(publications):
    publications.repository.recording_metadata_rows.return_value = []
    assert publications.recording_metadata_page('home', after=12) == {
        'after': 12, 'exhausted': True, 'tracks': []}
    publications.query.group_candidates.assert_not_called()
    publications.discovery.discovered_tracks_by_keys.assert_not_called()


def test_exact_selection_reuses_projection_without_reordering_ranks(publications):
    publications.repository.selected_rows.return_value = [
        ('all', 'fresh', {'id': 8}, [row('two', 2), row('one', 4)])]
    publications.discovery.candidate_tracks_by_keys.return_value = {
        'one': {'video_id': 'one'}, 'two': {'video_id': 'two'}}
    selected = publications.selected_candidates('home', [('all', 'fresh', ['one', 'two'])])
    assert [track['key'] for track in selected[0]] == ['two', 'one']
    assert [track['pool_rank'] for track in selected[0]] == [2, 4]


def test_page_budget_rejects_before_catalog_or_repository(publications):
    with pytest.raises(ValueError, match='16 pages'):
        publications.candidate_pages('home', [('all', 'fresh', -1)] * 17)
    with pytest.raises(ValueError, match='read budget'):
        publications.selected_candidates('home', [('all', 'fresh', ['one'] * 513)])
    publications.repository.candidate_rows.assert_not_called()
    publications.repository.selected_rows.assert_not_called()
    publications.query.group_candidates.assert_not_called()
