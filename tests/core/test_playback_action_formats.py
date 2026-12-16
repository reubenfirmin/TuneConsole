"""Upgrade interrupted playback and remote actions before normal use."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.core.test_action_work_migration import backup
from yt_playlist.composition.application_lifecycle import inbox_for_database
from yt_playlist.composition.store import Store
from yt_playlist.core import collection_recovery, fao
from yt_playlist.core.migrations import managed_layout, migrate, regular, schema_bootstrap
from yt_playlist.core.migrations import playback_action_formats as upgrade
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import collection_documents


def test_installed_draft_and_inbox_upgrade_before_use_and_once_only(tmp_path, monkeypatch):
    database = tmp_path / 'state.db'
    params = '{"keep":"all"}'
    with closing(sqlite3.connect(database)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            schema_bootstrap.install_release(conn, 1.)
        boundary = next(i for i, change in enumerate(regular.CHANGES) if change.name == managed_layout.NAME)
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn)
        body = collection_recovery.encode('action-draft', 1, params)
        digest = sha256(body).hexdigest()
        source = collection_recovery.directory(conn) / digest[:2] / (digest + '.json')
        fao.write(source, body)
        with conn:
            conn.execute("INSERT INTO actions(id,kind,status,revision,idempotency_key,intent_digest,draft_signature,"
                         "recovery_filename,recovery_digest,recovery_bytes) "
                         "VALUES (1,'merge_draft','draft',?,'legacy-action:1',?,'a|b',?,?,?)",
                         ('a' * 32, 'b' * 64, str(source), digest, len(body)))
    inbox = inbox_for_database(database, None).file
    row = dict(capture_id='first', kind='player', account_id=1, observed_at=1,
               sequence=7, rating_status=None, body={'videoId': 'song'})
    inbox.path.parent.mkdir(exist_ok=True)
    inbox.path.write_bytes(json.dumps({'format': 1, 'sequence': 9, 'captures': [row]}).encode())
    store = Store(database)
    with closing(store.conn):
        assert source.exists() and inbox.path.exists()
        store.init_schema()
        assert not source.exists() and not inbox.path.exists()
        assert store.actions.get_draft('a|b').params_json == params
        assert store.choice_capture.next() == row
        store.choice_capture.acknowledge('first')
    monkeypatch.setattr(upgrade, 'install', lambda *_: pytest.fail('Repeated action and playback migration'))
    reopened = Store(database)
    with closing(reopened.conn):
        reopened.init_schema()
        assert reopened.actions.get_draft('a|b').params_json == params
        assert reopened.choice_capture.next() is None
        assert reopened.choice_capture.capture_record('player', 1, {'videoId': 'new'}, 2)['sequence'] == 10


def test_interrupted_single_file_import_keeps_order_receipts_and_high_water_mark(tmp_path, monkeypatch):
    database = tmp_path / 'state.db'
    inbox = inbox_for_database(database, None).file
    first = dict(capture_id='played', kind='player', account_id=1, observed_at=1, sequence=4,
                 rating_status=None, body={'videoId': 'first', 'data': {'position': 10}}, projected=True)
    second = dict(capture_id='rated', kind='rating', account_id=1, observed_at=2, sequence=7,
                  rating_status='LIKE', body={'video_id': 'second', 'status': 'LIKE'}, frontend_applied=True)
    original = json.dumps({'format': 1, 'sequence': 12, 'captures': [first, second]}).encode()
    fao.write(inbox.path, fao.Content(original))
    publish = inbox._publish

    def interrupted(row):
        if row['sequence'] == 7:
            raise OSError('interrupted')
        publish(row)

    with monkeypatch.context() as patch:
        patch.setattr(inbox, '_publish', interrupted)
        with pytest.raises(OSError, match='interrupted'):
            upgrade.upgrade_inbox(inbox)
    assert fao.read(inbox.path).bytes == original
    assert list(inbox.rows()) == [first]
    reopened = inbox_for_database(database, None)
    upgrade.upgrade_inbox(reopened.file)
    upgrade.upgrade_inbox(reopened.file)
    assert not inbox.path.exists()
    assert list(reopened.file.rows()) == [first, second]
    assert reopened.capture_record('player', 1, {'videoId': 'third'}, 3)['sequence'] == 13
    reopened.acknowledge('played')
    assert reopened.next() == second


def test_duplicate_queue_entries_block_conversion_without_removing_source(tmp_path):
    inbox = inbox_for_database(tmp_path / 'state.db', None).file
    row = dict(capture_id='played', kind='player', account_id=1, observed_at=1, sequence=4,
               rating_status=None, body={'videoId': 'first'})
    original = json.dumps({'format': 1, 'sequence': 4, 'captures': [row, row]}).encode()
    fao.write(inbox.path, fao.Content(original))
    with pytest.raises(MigrationError, match='Duplicate'):
        upgrade.upgrade_inbox(inbox)
    assert fao.read(inbox.path).bytes == original
    assert inbox.pending() == 0


def test_draft_and_uncertain_deletion_survive_cutover(file_backed_store, tmp_path):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    actions = []
    for remote in ('historical', 'current'):
        store.playlists.upsert_playlist(account, remote, remote, 2, '', 1)
        entry = dict(identity=account, ytm=remote, phase='pending', backup=backup(tmp_path, account, remote))
        actions.append(store.actions.record_action('delete_playlist', '{}', '{}', 'delete_pending',
                                                   json.dumps({'deletions': [entry]}), 2))
    params = '{"keep":"all"}'
    draft = store.actions.record_action('merge_draft', params, 'a|b', 'draft', None, 1)
    with store.conn.atomic():
        reference = collection_documents.publish(store.conn, 'action-draft', draft, params)
        store.conn.execute('UPDATE actions SET recovery_filename=?,recovery_digest=?,recovery_bytes=? WHERE id=?',
                           (*reference, draft))
        store.conn.execute("UPDATE actions SET idempotency_key='legacy-action:'||id WHERE id=?", (actions[0],))
    retired = set()
    with store.conn.atomic():
        upgrade.install(store.conn, retired)
    assert retired == {Path(reference[0])}
    row = store.actions.repository.header(draft)
    prepared = tuple(row[key] for key in ('recovery_filename', 'recovery_digest', 'recovery_bytes'))
    assert collection_recovery.read(*prepared, kind='action-draft', owner=draft) == dict(params=params, undo=None)
    with store.conn.atomic():
        upgrade.install(store.conn, None)
    assert store.actions.repository.header(draft) == row
    assert store.actions.get_draft('a|b').params_json == params
    store.actions.update_draft(draft, '{}')
    assert store.actions.get_draft('a|b').params_json == '{}'
    assert json.loads(store.actions.get_action(actions[0]).undo_json)['deletions'][0]['phase'] == 'uncertain'
    with pytest.raises(ValueError, match='outcome is unknown'):
        store.actions.require_known_remote_outcome(account, 'historical')
    with pytest.raises(ValueError, match='unsent intent'):
        store.actions.begin_deletion(actions[0], account, 'historical', 3)
    store.actions.release_deletion(store.actions.begin_deletion(actions[0], account, 'historical', 3, reconcile=True))
    store.actions.release_deletion(store.actions.begin_deletion(actions[1], account, 'current', 3))
