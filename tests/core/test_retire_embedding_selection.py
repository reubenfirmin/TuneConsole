"""Upgrade real release storage, including the selector's managed documents."""
from contextlib import closing

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core import file_paths
from yt_playlist.core.migrations import schema_bootstrap
from yt_playlist.repos import embeddings
from yt_playlist.repos.state_document_files import Owner


@pytest.mark.parametrize('method', ['svd', 'item2vec'])
def test_retire_selector_preserves_independent_fits_and_listens(tmp_path, method):
    path = tmp_path / 'selector.db'
    store = Store(path)
    with closing(store.conn) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        schema_bootstrap.install_release(conn, 1.)
        conn.execute("INSERT INTO accounts(id,label,is_master) VALUES (1,'Main',1)")
        conn.execute("INSERT INTO recordings(id,identity_key) VALUES (1,'song|artist')")
        conn.execute("INSERT INTO artists(id,name,provisional) VALUES (1,'Artist',1)")
        conn.execute("INSERT INTO rec_model_selection_runs(id,started_at) VALUES (1,1)")
        conn.executemany("INSERT INTO settings(key,value) VALUES (?,?)",
                         [('rec_embed_method', method), ('rec_dim', '16')])
        vector = bytes.fromhex('0000803F') * 16
        for space in ('rec_vectors', 'rec_content_vectors', 'rec_artist_vectors'):
            key = '@artist:1' if space == 'rec_artist_vectors' else 'song|artist'
            embeddings.publish(conn, space, [(key, vector)], replace=True)
        documents = Owner('model-run-artifacts', prefixes=('result:', 'forecast:', 'restore:'))
        for prefix in documents.prefixes:
            documents.write(conn, prefix + '1', {'dim': 16})
        paths = list(documents.references(conn))
        assert len(paths) == 3 and all(p.is_file() for p in paths)
        unrelated = file_paths.directory(conn, documents.domain) / 'unrelated'
        unrelated.write_text('keep')
        Owner('worker-documents', ('daily_model_schedule',)).write(conn, 'daily_model_schedule', {'next_at': 1})
        Owner('taste-controls', ('rec_selection_paused',)).write(conn, 'rec_selection_paused', '1')
        Owner('recommendation-preparation', ('content_preparation_full',)).write(
            conn, 'content_preparation_full', {'config': [method, '16', None, None]})
        store._bind_repositories()
        store.history.record_play_event(1, 'song|artist', 'video', 1000)
        original = dict(conn.execute("SELECT * FROM play_events WHERE account_id=1").fetchone())
        assert original['played_at'] == 1000
        conn.execute('UPDATE rec_vibe_pending SET refresh_acknowledged=refresh_revision WHERE position=0')
    upgraded = Store(path)
    with closing(upgraded.conn) as conn:
        upgraded.init_schema()
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='rec_model_selection_runs'").fetchone()
        assert not conn.execute("SELECT 1 FROM collection_file_writes WHERE kind='model-run-artifacts' "
                                "OR owner_id IN ('daily_model_schedule','rec_selection_paused')").fetchone()
        assert all(not p.exists() for p in paths) and unrelated.read_text() == 'keep'
        assert upgraded.settings.get_setting('rec_embed_method') is None
        assert upgraded.settings.get_setting('rec_dim') == ('16' if method == 'svd' else None)
        assert upgraded.settings.get_setting('rec_preparation_full') is None
        if method == 'item2vec':
            assert upgraded.rec_refresh.has_pending_changes()
        assert embeddings.count(conn, 'rec_vectors') == int(method == 'svd')
        assert embeddings.count(conn, 'rec_content_vectors') == embeddings.count(conn, 'rec_artist_vectors') == 1
        assert dict(conn.execute("SELECT * FROM play_events WHERE account_id=1").fetchone()) == original
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
