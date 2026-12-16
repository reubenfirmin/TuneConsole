"""DAO suite for ActionRepo (the undoable action log)."""
import json
from yt_playlist.core import sqlite as sqlite3
from contextlib import closing

import pytest

from tests.core.test_action_work_migration import backup
from tests.core.test_predecessor_writes import installed


def deletion_accounts(store):
    with store.conn:
        store.conn.executemany('INSERT INTO accounts(id,label) VALUES (?,?)', [(7, 'Seven'), (8, 'Eight')])


def test_record_get_update(store):
    aid = store.actions.record_action("merge", "{}", "[]", "planned", "{}", 1.0)
    a = store.actions.get_action(aid)
    assert a.kind == "merge" and a.status == "planned" and a.executed_at is None
    store.actions.update_action(aid, "executed", 2.0)
    assert store.actions.get_action(aid).status == "executed"
    store.actions.update_action(aid, "undoing", 2.5)
    store.actions.update_action(aid, "undone", 3.0, undo_json='{"x":1}')
    a = store.actions.get_action(aid)
    assert a.status == "undone" and a.undo_json == '{"x":1}'


def test_get_actions_newest_first(store):
    a1 = store.actions.record_action("merge", "{}", "[]", "executed", "{}", 1.0)
    a2 = store.actions.record_action("move", "{}", "[]", "executed", "{}", 2.0)
    assert [a.id for a in store.actions.get_actions()] == [a2, a1]   # ORDER BY id DESC


def test_versions_filter_headers_without_materializing_action_documents(store, monkeypatch):
    first = store.actions.record_action('merge', '{}', '[]', 'planned', '{}', 1.)
    second = store.actions.record_action('merge', '{}', '[]', 'planned', '{}', 1.)
    store.actions.record_action('move', '{}', '[]', 'executed', '{}', 1.)
    before = store.actions.versions('merge')
    assert list(before.items()) == [(second, 'planned'), (first, 'planned')]
    store.actions.update_action(first, 'executed', 1.)

    def no_documents(*args):
        raise AssertionError('Header inspection must not load action bodies')

    monkeypatch.setattr(store.actions.documents, 'action', no_documents)
    assert store.actions.versions('merge') == {second: 'planned', first: 'executed'}
    assert store.actions.versions('unknown-kind') == {}


def test_get_action_missing_returns_none(store):
    assert store.actions.get_action(999) is None


@pytest.mark.parametrize('installed', [107], indirect=True)
def test_pending_deletion_matches_account_and_playlist_in_the_same_entry(installed):
    store, _ = installed
    deletion_accounts(store)
    def record(entries, status="delete_pending"):
        return store.actions.record_action("apply_merge", "{}", "{}", status,
                                           json.dumps({"deletions": entries}), 1)

    wanted = {"identity": 7, "ytm": "SOURCE"}
    older = record([wanted])
    newer = record([{"identity": 7, "ytm": "OTHER"}, wanted])
    record([{"identity": 8, "ytm": "SOURCE"}, {"identity": 7, "ytm": "OTHER"}])
    for status in ("executed", "delete_failed", "undoing", "undone"):
        record([wanted], status)
    record([])

    assert store.actions.get_pending_deletion(7, "SOURCE").id == newer
    assert store.actions.get_pending_deletion(9, "SOURCE") is None
    assert store.actions.get_pending_deletion(7, "MISSING") is None
    store.actions.update_action(newer, "executed", 2)
    assert store.actions.get_pending_deletion(7, "SOURCE").id == older
    store.actions.update_action(older, "executed", 3)
    assert store.actions.get_pending_deletion(7, "SOURCE") is None
    fresh = record([wanted])
    assert store.actions.get_pending_deletion(7, "SOURCE").id == fresh


@pytest.mark.parametrize('installed', [107], indirect=True)
def test_pending_deletion_excludes_completed_payloads_and_only_materializes_match(installed, monkeypatch):
    store, _ = installed
    deletion_accounts(store)
    from yt_playlist.controllers import action_documents as actions

    for _ in range(500):
        store.actions.record_action('merge', '{}', '[]', 'executed',
            json.dumps({'unrelated': 'historical payload' * 100}), 1)
    undo = json.dumps({"deletions": [{"identity": 7, "ytm": "SOURCE"}]})
    expected = store.actions.record_action("delete_playlist", "{}", "{}", "delete_pending", undo, 1)
    store.actions.record_action("delete_playlist", "{}", "{}", "delete_pending", "{}", 2)
    constructed = []
    original = actions.Action

    def action(*args):
        constructed.append(args[0])
        return original(*args)

    monkeypatch.setattr(actions, "Action", action)
    queries = []
    store.conn.set_trace_callback(queries.append)
    try:
        assert store.actions.get_pending_deletion(7, "SOURCE").id == expected
    finally:
        store.conn.set_trace_callback(None)
    assert constructed == [expected]
    query, = [sql for sql in queries if 'SELECT MAX(s.action_id)' in sql]
    plan = store.conn.execute("EXPLAIN QUERY PLAN " + query).fetchall()
    assert any('SEARCH t USING' in row[3] for row in plan), [row[3] for row in plan]


@pytest.mark.parametrize('installed', [107], indirect=True)
def test_failed_deletion_lookup_matches_one_entry_and_preserves_manual_pending_lookup(installed):
    store, _ = installed
    deletion_accounts(store)
    def record(entries, status="delete_failed"):
        return store.actions.record_action("gc_generated", "{}", "{}", status,
                                           json.dumps({"deletions": entries}), 1)

    wanted = {"identity": 7, "ytm": "SOURCE", "phase": "failed"}
    older = record([wanted])
    newest = record([wanted])
    record([{"identity": 8, "ytm": "SOURCE"}, {"identity": 7, "ytm": "OTHER"}])
    for status in ("executed", "undone", "undo_failed"):
        record([wanted], status)
    assert store.actions.get_failed_deletion(7, "SOURCE").id == newest
    assert store.actions.get_pending_deletion(7, "SOURCE") is None
    assert store.actions.get_failed_deletion(9, "SOURCE") is None
    store.actions.update_action(newest, "undoing", 2)
    store.actions.update_action(newest, "undone", 3)
    assert store.actions.get_failed_deletion(7, "SOURCE").id == older


def test_pending_deletion_keeps_header_and_children_in_the_same_snapshot(installed, tmp_path):
    store, _ = installed
    deletion_accounts(store)
    store.playlists.upsert_playlist(7, 'SOURCE', 'Source', 2, '', 1)
    entry = {'identity': 7, 'ytm': 'SOURCE', 'phase': 'pending', 'backup': backup(tmp_path, 7, 'SOURCE')}
    action = store.actions.record_action('delete_playlist', '{}', '{}', 'delete_pending',
                                         json.dumps({'deletions': [entry]}), 2)
    claim = store.actions.begin_deletion(action, 7, 'SOURCE', 3)
    store.actions.release_deletion(claim)

    writes = []
    with closing(sqlite3.connect(store._db_path, timeout=1)) as writer:
        def change_status_before_reading_targets(sql):
            if not writes and sql.startswith('SELECT * FROM action_targets WHERE'):
                with writer:
                    updated = writer.execute("UPDATE actions SET status='delete_failed' WHERE id=?", (action,))
                writes.append(updated.rowcount)

        store.conn.set_trace_callback(change_status_before_reading_targets)
        try:
            pending = store.actions.get_pending_deletion(7, 'SOURCE')
        finally:
            store.conn.set_trace_callback(None)

    assert writes == [1]
    assert pending.id == action and pending.status == 'delete_pending'
    assert json.loads(pending.undo_json)['deletions'][0]['phase'] == 'uncertain'
    assert not store.conn.in_transaction
    assert store.actions.get_pending_deletion(7, 'SOURCE') is None
