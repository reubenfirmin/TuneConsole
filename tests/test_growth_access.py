"""Detached destination presentation and saved historical prefixes."""
import pytest

from yt_playlist.rec import account_growth, growth_access


@pytest.mark.parametrize('area,used,expected', [
    ('directions', 'listening', True), ('album-choices', 'albums', True),
    ('radio', 'radio', True), ('vibes', 'vibes', True), ('tv', 'tv', True),
    ('discover', 'listening', True), ('album-choices', 'radio', True), ('radio', 'albums', False),
])
def test_saved_use_keeps_exactly_its_main_path_prefix(store, area, used, expected):
    store.onboarding_progress.record(1000, used=(used,))
    assert account_growth.retained_access(store, area) is expected
    assert growth_access.has_access(account_growth.view(store, 1000), area) is expected


def test_unknown_and_unearned_destinations_remain_closed(store):
    assert not account_growth.retained_access(store, 'radio')
    store.onboarding_progress.record(1000, used=('vibes',))
    assert not account_growth.retained_access(store, 'setup')
    assert not account_growth.retained_access(store, 'recent')


def test_optional_revisit_does_not_block_the_main_path(store):
    store.onboarding_progress.record(1000, usable=growth_access.MAIN_PATH)
    state = account_growth.view(store, 1000)
    assert state['complete']
    assert not state['ready_areas']['rediscover']
