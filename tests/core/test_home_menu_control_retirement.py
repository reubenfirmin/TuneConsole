"""Installed upgrade removes settings for retired whole-menu allocation."""

from contextlib import closing

import pytest

from tests.genre_catalog_support import bound_catalog
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.core.migrations import regular, schema_bootstrap
from yt_playlist.core.migrations import retire_home_menu_controls as retirement
from yt_playlist.composition.store import Store


RETIREMENT_VERSION = next(change.version for change in regular.CHANGES if change.name == retirement.NAME)


def test_upgrade_removes_only_retired_menu_settings(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'before-home-menu-controls.db')
    with closing(store.conn):
        with store.conn.atomic():
            schema_bootstrap.install_release(store.conn, 1)
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:RETIREMENT_VERSION - 1])
            store.init_schema()
        assert store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == RETIREMENT_VERSION - 1
        for key in retirement.KEYS:
            store.settings.set_setting(key, '0.3')
        store.settings.set_setting('rec_param:bandit_window_d', '45')
        store.settings.set_setting('rec_param:bandit_reward_choice', '0.4')

        regular.migrate(store.conn)

        assert store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == len(regular.CHANGES)
        assert all(store.settings.get_setting(key) is None for key in retirement.KEYS)
        assert store.settings.get_setting('rec_param:bandit_window_d') == '45'
        assert store.settings.get_setting('rec_param:bandit_reward_choice') == '0.4'
        regular.validate(store.conn)


def test_validation_rejects_reintroduced_menu_settings(store):
    store.settings.set_setting(retirement.KEYS[0], '0.3')
    with pytest.raises(MigrationError, match='Retired Home menu controls remain installed'):
        regular.validate(store.conn)
