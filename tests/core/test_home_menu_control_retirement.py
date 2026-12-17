"""Retired Home menu settings cannot be reintroduced."""
import pytest

from yt_playlist.core.migrations import MigrationError, current


@pytest.mark.parametrize('key', ['rec_param:bandit_exploration', 'rec_param:bandit_size_power'])
def test_validation_rejects_reintroduced_menu_settings(store, key):
    store.settings.set_setting(key, '0.3')
    with pytest.raises(MigrationError, match='Retired settings key'):
        current.validate(store.conn)
