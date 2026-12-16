"""Schema diagnostics for shared policies."""
import pytest

from yt_playlist.core.migrations.runner import MigrationError


def test_current_schema_rejects_missing_recommendation_pool_uniqueness(tmp_path, consumer_store):
    store = consumer_store(tmp_path / 'state.db')
    store.conn.execute('DROP INDEX uq_current_list')
    with pytest.raises(MigrationError, match='uq_current_list'):
        store.init_schema()
