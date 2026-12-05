import pytest

from tests.repository_mock_support import no_database, repository_store
from yt_playlist.rec import taste_analysis


@pytest.fixture
def breadth_store(no_database):
    return repository_store(
        rec_query={'genre_play_distribution': {}},
        genres={'feature_axes': {'Techno': ('techno', None),
                                 'Hard Rock': ('rock', None),
                                 'Jazz': ('jazz', None),
                                 'Hip Hop': ('hip hop', None)}},
        values={'_read_only': True},
    )


def test_narrow_library_has_low_breadth(breadth_store):
    breadth_store.rec_query.genre_play_distribution.return_value = {'Techno': 10}
    assert taste_analysis.taste_breadth(breadth_store)["breadth"] == 0.0


def test_eclectic_library_has_high_breadth(breadth_store):
    breadth_store.rec_query.genre_play_distribution.return_value = {
        'Techno': 5, 'Hard Rock': 5, 'Jazz': 5, 'Hip Hop': 5,
    }
    assert taste_analysis.taste_breadth(breadth_store)["breadth"] > 0.9


def test_breadth_zero_when_untagged(breadth_store):
    assert taste_analysis.taste_breadth(breadth_store)["breadth"] == 0.0


def test_liked_landscape_keeps_missing_evidence_visible_and_separates_the_lenses():
    rows = [('jazz', 1, '{"name":"Blue room"}', 3),
            ('jazz', 2, '{"name":"Quiet jazz"}', 1),
            ('techno', 3, '{"name":"Late pulse"}', 2),
            (None, None, None, 4)]
    result = taste_analysis.liked_landscape(rows, family_labels={'jazz': 'Jazz', 'techno': 'Techno'})
    assert (result['total'], result['genre_known'], result['group_mapped'], result['group_count']) == (10, 6, 6, 3)
    assert [(row['name'], row['count']) for row in result['families']] == [('Jazz', 4), ('Techno', 2)]
    assert [(row['name'], row['count']) for row in result['groups']] == [
        ('Blue room', 3), ('Late pulse', 2), ('Quiet jazz', 1)]
    assert sum(row['share'] for row in result['families']) == pytest.approx(100)
    assert sum(row['share'] for row in result['groups']) == pytest.approx(100)


def test_liked_landscape_does_not_turn_unknown_songs_into_a_narrow_score():
    result = taste_analysis.liked_landscape([(None, None, None, 20)], family_labels={})
    assert result == {'total': 20, 'genre_known': 0, 'group_mapped': 0,
                      'families': [], 'groups': [], 'group_count': 0}


def test_liked_landscape_keeps_every_small_group_in_the_matrix():
    rows = [(None, index, f'{{"name":"Region {index}"}}', index + 1) for index in range(12)]
    result = taste_analysis.liked_landscape(rows, family_labels={})
    assert len(result['groups']) == 12
    assert [(row['name'], row['count']) for row in result['groups'][-2:]] == [
        ('Region 1', 2), ('Region 0', 1)]
    assert sum(row['count'] for row in result['groups']) == result['total']


def test_heatmap_keeps_full_precision_of_relationship_scores():
    definitions = [(1, '{"name":"Blue room"}'), (2, '{"name":"Late pulse"}')]
    crossings = [(1, 2, .69999, .123456)]
    result = taste_analysis.liked_landscape([(None, group, name, 1) for group, name in definitions],
                                          family_labels={})
    graph = taste_analysis.liked_group_graph(result, definitions, crossings)
    assert graph['edges'] == [[1, 2, .69999, .123456]]
