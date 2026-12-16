"""Populated normal upgrades preserve preferences and retire the old documents."""
from contextlib import closing
import json
import shutil
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.core.migrations import enrichment_preference_storage as upgrade
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.providers import enrichment
from yt_playlist.providers.enrichment_configuration import EnrichmentConfiguration


@pytest.fixture(scope='module')
def preference_predecessor(tmp_path_factory):
    path = tmp_path_factory.mktemp('preference-predecessor') / 'state.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1.)
        boundary = next(i for i, change in enumerate(regular.CHANGES) if change.name == upgrade.NAME)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn)
    return path


@pytest.fixture
def preference_database(tmp_path, preference_predecessor):
    path = tmp_path / 'state.db'
    shutil.copyfile(preference_predecessor, path)
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        yield conn, path


def test_populated_upgrade_and_normal_configuration_survive_restart(preference_database):
    conn, path = preference_database
    old = {'enrichment_order': json.dumps([
        {'name': 'deezer', 'enabled': False}, {'name': 'acousticbrainz', 'enabled': True},
        {'name': 'unknown', 'enabled': False}, {'name': 'musicbrainz', 'enabled': True}]),
        'genres_seeded': '1', 'genre_catalog_revision': 'previous-catalog',
        'genre_defaults': json.dumps(['Rock', 'Retired historical name', 'Rock'])}
    with conn:
        conn.executemany('INSERT OR REPLACE INTO settings VALUES (?,?)', old.items())
    before = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
    migrate(conn)
    migrate(conn)
    regular.validate(conn)
    after = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
    assert after[:len(before)] == before
    assert not conn.execute('SELECT key FROM settings WHERE key IN (?,?,?,?)', upgrade.OLD_KEYS).fetchall()
    store = Store(path)
    try:
        store.init_schema()
        config = enrichment.load_config(store)
        assert [item['name'] for item in config][:3] == ['deezer', 'musicbrainz', 'acousticbrainz']
        assert config[0]['enabled'] is False
        assert store.genres.repository.catalog_state() == {
            'initialized': True, 'revision': 'previous-catalog', 'defaults': ['Retired historical name', 'Rock']}
        # The ordinary Setup command and the worker reader share the same scalar preferences.
        EnrichmentConfiguration(store.settings, store.genres).save([
            {'name': 'lastfm', 'enabled': False}, {'name': 'musicbrainz', 'enabled': True}])
    finally:
        store.conn.close()
    reopened = Store(path)
    try:
        reopened.init_schema()
        config = enrichment.load_config(reopened)
        assert config[0]['name'] == 'lastfm' and config[0]['enabled'] is False
        assert all(isinstance(value, str) and value.isdecimal() for key, value in reopened.settings.get_settings(
            [f'enrichment:{item["name"]}:{field}' for item in config for field in ('position', 'enabled')]).items())
        assert reopened.genres.repository.catalog_state()['defaults'] == ['Retired historical name', 'Rock']
    finally:
        reopened.conn.close()
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('baseline', [None, [], ['No longer in the catalog']])
def test_absent_empty_and_historical_baselines_remain_distinct(preference_database, baseline):
    conn, _ = preference_database
    with conn:
        conn.executemany('DELETE FROM settings WHERE key=?', [(key,) for key in upgrade.OLD_KEYS])
        if baseline is not None:
            conn.execute('INSERT INTO settings VALUES (?,?)', ('genre_defaults', json.dumps(baseline)))
    migrate(conn)
    state = conn.execute('SELECT initialized,catalog_revision,has_default_baseline FROM genre_catalog_state').fetchone()
    assert tuple(state) == (0, None, int(baseline is not None))
    assert [row[0] for row in conn.execute('SELECT genre_name FROM genre_default_baseline')] == (baseline or [])


@pytest.mark.parametrize('raw', ['{broken', '{}', 'null'])
def test_invalid_old_provider_document_preserves_existing_default_behavior(preference_database, raw):
    conn, _ = preference_database
    with conn:
        conn.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('enrichment_order', raw))
    migrate(conn)
    values = dict(conn.execute("SELECT key,value FROM settings WHERE key LIKE 'enrichment:%'"))
    assert values['enrichment:musicbrainz:position'] == '0'
    assert values['enrichment:itunes:enabled'] == '1'


@pytest.mark.parametrize('raw', ['{broken', '{}', 'null', '["Rock", 3]', '[""]'])
def test_invalid_baseline_rolls_back_without_advancing_history(preference_database, raw):
    conn, _ = preference_database
    with conn:
        conn.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('genre_defaults', raw))
    before = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
    with pytest.raises(MigrationError, match='genre-default baseline'):
        migrate(conn)
    assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')] == before
    assert conn.execute("SELECT value FROM settings WHERE key='genre_defaults'").fetchone()[0] == raw
    assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='genre_catalog_state'").fetchall()


def test_scalar_provider_save_is_atomic_and_wakes_readiness_once(store):
    enrichment.save_config(store, [{'name': 'lastfm', 'enabled': False}])
    before = enrichment.load_config(store)
    with store.conn:
        store.conn.execute("CREATE TEMP TRIGGER fail_provider_preference BEFORE UPDATE ON settings "
                           "WHEN NEW.key='enrichment:lastfm:enabled' "
                           "BEGIN SELECT RAISE(ABORT,'interrupted preference save'); END")
    with pytest.raises(sqlite3.IntegrityError, match='interrupted preference save'):
        enrichment.save_config(store, [{'name': 'deezer', 'enabled': False}])
    assert enrichment.load_config(store) == before
    store.conn.execute('DROP TRIGGER fail_provider_preference')
    calls = []
    store.settings.onboarding_configuration = lambda: calls.append(enrichment.load_config(store))
    enrichment.save_config(store, [{'name': 'deezer', 'enabled': False}])
    assert len(calls) == 1 and calls[0][0]['name'] == 'deezer'
    assert calls[0][0]['enabled'] is False
