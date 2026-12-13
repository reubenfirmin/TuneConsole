"""Upgrade both forms of pending work and per-account cooldowns in one transaction."""
from contextlib import closing
from dataclasses import replace
import json

import pytest

from tests.core.test_repository_publication_guards_2249 import install_publication_predecessor
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import content_and_exposure, migrate, regular
from yt_playlist.repos import content_work, recommendation_impressions as views


def test_queue_and_exposure_upgrade_restarts_after_rollback(tmp_path, monkeypatch):
    path = tmp_path / 'previous.db'
    store = Store(path)
    boundary = next(i for i, c in enumerate(regular.CHANGES) if c.name == content_and_exposure.NAME)
    with closing(store.conn) as conn:
        install_publication_predecessor(store, boundary)
        with conn.atomic():
            conn.execute("INSERT INTO recordings(identity_key) VALUES ('known')")
            content_work.enqueue(conn, ['missing', 'known', 'missing'])
            conn.executemany('INSERT INTO settings(key,value) VALUES (?,?)', [
                ('recommendation_impression_counts:card', json.dumps({'a:songs': [7, 8.5], 'b:songs': [1, 3]})),
                ('recommendation_impression_counts:into_recently', json.dumps({'story': [2, 10]}))])
        pending = content_work.pending(conn, 50)
        change = regular.CHANGES[boundary]
        def interrupt(connection, context):
            change.apply(connection, context)
            raise RuntimeError('interrupted conversion')
        with monkeypatch.context() as trial:
            trial.setattr(regular, 'CHANGES', (*regular.CHANGES[:boundary], replace(change, apply=interrupt)))
            with pytest.raises(RuntimeError, match='interrupted conversion'):
                migrate(conn)
        assert content_work.pending(conn, 50) == pending
        assert conn.execute("SELECT count(*) FROM settings WHERE key GLOB 'recommendation_impression_counts:*'").fetchone()[0] == 2
        store.init_schema()
        assert content_work.pending(conn, 50) == pending
        with conn.atomic():
            content_work.enqueue(conn, ['missing'])
            content_work.acknowledge(conn, pending)
        later, = content_work.pending(conn, 50)
        assert later[0] == 'missing' and later[1] > max(revision for _, revision in pending)
        assert store.rec_ledger.bump_card_view('a:songs', 13) == 8
        assert not store.rec_ledger.record_story_views(['story'], 11)
    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()
        assert content_work.pending(conn, 50) == [later]
        assert views.counts(conn, views.CARD) == {'a:songs': [8, 13], 'b:songs': [1, 3]}
        assert store.rec_ledger.record_story_views(['story'], 10 + views.STORY_VIEW_COOLDOWN_S)
        assert store.rec_ledger.story_views()['story']['views'] == 3
        assert store.rec_ledger.bump_card_view('fresh', 15) == 1
        assert store.rec_ledger.bump_card_view('fresh', 18) == 2
        with conn.atomic():
            views.rekey(conn, 'fresh', 'b:songs')
        assert tuple(conn.execute("""SELECT views,first_shown,last_shown FROM recommendation_exposure_counts
                                     WHERE surface='card' AND subject='b:songs'""").fetchone()) == (3, 3, 18)
        with conn.atomic():
            views.clear(conn)
        assert not views.counts(conn, views.CARD) and not store.rec_ledger.story_views()
