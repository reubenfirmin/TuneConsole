"""Shared-model pending visibility and exact SQL completion on a tiny owner."""
from contextlib import closing
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.repos.vibe_models import VibeModelsRepo


@pytest.mark.parametrize('mismatch', ['id', 'generation', 'size'])
def test_wrong_model_cannot_complete_committed_pending_work(file_backed_store, tmp_path, mismatch):
    repo = VibeModelsRepo(file_backed_store)
    identity = repo.reserve_file('a'*64, 50)
    with closing(sqlite3.connect(tmp_path / 'store.db')) as observer:
        assert observer.execute("SELECT CAST(owner_id AS INTEGER),file_status FROM collection_file_writes "
                                "WHERE kind='vibe-model'").fetchone() == (identity, 'pending')
    assert repo.file_reference('a'*64) is None
    with pytest.raises(ValueError):
        repo.complete_file(identity+1 if mismatch == 'id' else identity,
                           'b'*64 if mismatch == 'generation' else 'a'*64,
                           51 if mismatch == 'size' else 50)
    assert repo.file_reference('a'*64) is None
    repo.complete_file(identity, 'a'*64, 50)
    assert repo.file_reference('a'*64) == identity
