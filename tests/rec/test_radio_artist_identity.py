"""On Air spacing survives incomplete or separate provider artist identities."""
import pytest

from yt_playlist.rec import radio_rotation


@pytest.mark.parametrize('previous_ids,current_ids', [
    (['@artist:1268'], ['@artist:1808']),
    (['@artist:1268'], []),
    ([], ['@artist:1808']),
])
def test_same_complete_artist_credit_counts_as_a_repeat(previous_ids, current_ids):
    previous = dict(key='start', artist='Kula Shaker', artist_ids=previous_ids)
    current = dict(key='golden', artist='  KULA   SHAKER ', artist_ids=current_ids)
    assert radio_rotation.artist_gap(current, [previous]) == 1
    assert radio_rotation.spaced_prefix([current], [previous]) == []


def test_shared_performer_counts_across_different_complete_credits():
    previous = dict(artist='Rita Payés, Elisabeth Roma', artist_ids=['rita', 'elisabeth'])
    current = dict(artist='Rita Payés, Lau Noah', artist_ids=['rita', 'lau'])
    assert radio_rotation.artist_gap(current, [previous]) == 1


def test_unknown_credits_do_not_collide_or_get_split_at_punctuation():
    assert radio_rotation.artist_gap({'artist': ''}, [{'artist': ''}]) == 7
    assert radio_rotation.artist_gap({'artist': 'Wind'}, [{'artist': 'Earth, Wind & Fire'}]) == 7
