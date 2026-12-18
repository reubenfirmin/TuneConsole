"""Saving provider preferences is atomic."""
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.providers import enrichment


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
