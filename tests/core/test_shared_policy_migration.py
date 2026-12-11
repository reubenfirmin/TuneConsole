"""Schema diagnostics for shared policies."""
import pytest

from yt_playlist.core.migrations.runner import MigrationError


def test_current_schema_rejects_missing_recommendation_pool_guard(tmp_path, consumer_store):
    store = consumer_store(tmp_path / 'state.db')
    store.conn.execute('DROP TRIGGER complete_recommendation_pool_selection')
    with pytest.raises(MigrationError, match='complete_recommendation_pool_selection'):
        store.init_schema()
