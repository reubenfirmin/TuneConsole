"""Current Home publishing excludes retired surfaces."""
import pytest


@pytest.mark.parametrize('surface', ['home_prepared', 'home_tuned', 'home_choice'])
def test_retired_menu_cannot_be_published_again(store, surface):
    with pytest.raises(ValueError, match='Retired'):
        store.rec_proposals.put_proposals(surface, {'menus': []}, 10)
    with pytest.raises(ValueError, match='Retired'):
        store.rec_proposals.publish_prepared_home('{}', 10, surface=surface)
    with pytest.raises(ValueError):
        with store.rec_proposals.prepare_home('{}', 10, surface=surface):
            pytest.fail('Retired output admitted')
    assert store.rec_proposals.get_proposals(surface) is None
