"""Populated upgrades and transactional file publications retain user state."""
from contextlib import closing
import json
import shutil
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.controllers.managed_file_retention import ManagedFileRetention
from yt_playlist.core import fao
from yt_playlist.core.file_paths import document_record_path as record_path
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.core.migrations import state_document_storage as upgrade
from yt_playlist.core.migrations import retire_recommendation_counters
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import mix_choices
from yt_playlist.repos.collection_retention import CollectionRetentionRepo
from yt_playlist.repos.companion_ordering import CompanionOrderingRepo
from yt_playlist.repos.managed_file_candidates import Orphans
from yt_playlist.repos.managed_file_retention import ManagedFileRetentionRepo
from yt_playlist.repos.state_document_files import COMMANDS, CONTEXTS, HISTORY, HOME, LISTENER, PATTERNS


@pytest.fixture(scope='module')
def document_predecessor(tmp_path_factory):
    path = tmp_path_factory.mktemp('document-predecessor') / 'state.db'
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
def document_database(tmp_path, document_predecessor):
    path = tmp_path / 'state.db'
    shutil.copyfile(document_predecessor, path)
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        yield conn, path


def test_counter_removal_preserves_replay_cursors_reports_and_refreshes(document_database):
    conn, path = document_database
    old = ['policy', 100, [3, 8, 12, 29], 4, 5, 6, 7, 'groups']
    work = {'until': 35, 'after': [14, 3], 'ratings_after': [13, 1], 'inputs': old}
    current = {'inputs': old, 'through': 36}
    permanent = {'inputs': old, 'through': 34, 'weights': {'artist:One': 1.2}, 'current': current}
    patterns = {'id': 42, 'document': {'support': 7, 'listening_inputs': [100, 200, 17, 9]}}
    triggers = dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger' "
                                 "AND instr(sql,'recommendation_evidence_revision')"))
    assert len(triggers) == 35
    with conn:
        conn.executemany('INSERT INTO settings(key,value) VALUES (?,?)', [
            (key, json.dumps({'payload': json.dumps(value), 'updated_at': 36}))
            for key, value in zip(upgrade.LISTENER_KEYS, (permanent, work))])
        conn.execute("INSERT INTO settings VALUES ('choice_learned:recurring_now',?)", (json.dumps(patterns),))
    boundary = next(i for i, change in enumerate(regular.CHANGES)
                    if change.name == retire_recommendation_counters.NAME)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
        migrate(conn)
        migrate(conn)
    assert not conn.execute("SELECT 1 FROM settings WHERE key IN "
                            "('recommendation_evidence_revision','content_input_revision')").fetchone()
    updated = dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'"))
    for name, trigger in triggers.items():
        assert updated[name].partition(' BEGIN ')[0] == trigger.partition(' BEGIN ')[0]
        assert updated[name].count('recommendation_refresh_revision') == 1
        assert 'recommendation_evidence_revision' not in updated[name]
    revised = ['policy', [3, 8, 12, 29, 0, 0, 0], 4, 5, 6, 7, 'groups']
    assert LISTENER.read(conn, 'replay')['payload'] == {**work, 'inputs': revised}
    assert LISTENER.read(conn, 'permanent')['payload'] == {
        **permanent, 'inputs': revised, 'current': {**current, 'inputs': revised}}
    assert PATTERNS.read(conn, 'current') == {
        'id': 42, 'document': {'support': 7, 'listening_inputs': [0] * 7 + [17, 9]}}


def test_populated_normal_upgrade_preserves_documents_ids_and_history(document_database):
    conn, path = document_database
    old = {key: {'payload': json.dumps({'cursor': index, 'support': [2, 5]}), 'updated_at': 20.}
           for index, key in enumerate(upgrade.LISTENER_KEYS)}
    old.update({
        'library_taste_summary': {'payload': json.dumps({'genres': ['Dub']}), 'built_at': 21.},
        'home_shown': {'epoch': 3, 'built_at': 22., 'signatures': ['b', 'a']},
        'home_mix_vibe_updated_at_session': ['account', 19.],
        'early_adopter_previous_history': {'installed_numbered_history': [[1, 'Original', 1.]]},
        'repair_shared_policies_v1': {'repaired': ['first'], 'at': 23.},
        'choice_learned:recurring_now': {'id': 47, 'built_at': 24.,
                                       'document': {'schema': 9, 'developing': [2, 3], 'support': 17}},
        'choice_context:independent:captured': {'context': {'hour': 8}, 'at': 25.},
        'command_definition:second': {'name': 'Second', 'argv': ['tool', '  exact  '],
                                      'enabled': False, 'trigger': {'kind': 'manual'}},
        'command_definition:first': {'name': 'First', 'argv': ['tool'], 'triggers': [{'kind': 'like'}]},
    })
    with conn:
        conn.executemany('INSERT OR REPLACE INTO settings VALUES (?,?)',
                         [(key, json.dumps(value)) for key, value in old.items()])
    before = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
    migrate(conn)
    migrate(conn)
    upgrade.validate(conn)
    assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')][:len(before)] == before
    assert not set(old) & {row[0] for row in conn.execute('SELECT key FROM settings')}
    for index, name in enumerate(LISTENER.names):
        assert LISTENER.read(conn, name) == {'payload': {'cursor': index, 'support': [2, 5]}, 'updated_at': 20.}
    assert HOME.read(conn, 'taste-summary') == {'payload': {'genres': ['Dub']}, 'built_at': 21.}
    assert HOME.read(conn, 'offer-window') == old['home_shown']
    assert HOME.read(conn, 'vibe-session') == old['home_mix_vibe_updated_at_session']
    assert HISTORY.read(conn, 'previous') == old['early_adopter_previous_history']
    assert HISTORY.read(conn, 'shared-policy-repair') == old['repair_shared_policies_v1']
    assert PATTERNS.read(conn, 'current') == {'id': 47, 'built_at': 24., 'document': {'developing': [2, 3], 'support': 17}}
    assert mix_choices.projection_facts(conn, None, 'captured', mixes=False)['context'] == {'hour': 8}
    commands = COMMANDS.read(conn, 'definitions')
    assert [value['id'] for value in commands] == ['command_definition:second', 'command_definition:first']
    assert commands[0]['triggers'] == [] and commands[0]['argv'] == ['tool', '  exact  ']
    reopened = Store(path)
    with closing(reopened.conn):
        reopened.init_schema()
        assert COMMANDS.read(reopened.conn, 'definitions') == commands
        assert HOME.read(reopened.conn, 'offer-window') == old['home_shown']
        assert CONTEXTS.read(reopened.conn, 'choice_context:independent:captured')['at'] == 25.
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('new_vibe', [['current', 20.], None])
def test_home_session_upgrade_recovers_recreated_settings(document_database, monkeypatch, new_vibe):
    conn, path = document_database
    vibe = 'home_mix_vibe_updated_at_session'
    ordinary = 'home_mix_tuning_updated_at_session'
    with conn:
        conn.execute('INSERT INTO settings VALUES (?,?)', (vibe, json.dumps(['previous', 1.])))
    boundary = next(i for i, change in enumerate(regular.CHANGES) if change.name == 'home_session_files')
    with monkeypatch.context() as patch:
        patch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
        migrate(conn)
    assert HOME.read(conn, 'vibe-session') == ['previous', 1.]
    with conn:
        conn.executemany('INSERT INTO settings VALUES (?,?)', [
            (vibe, json.dumps(new_vibe)), (ordinary, json.dumps(['current', 18.])),
        ])
    migrate(conn)
    assert not conn.execute('SELECT key FROM settings WHERE key IN (?,?)', (vibe, ordinary)).fetchall()
    reopened = Store(path)
    with closing(reopened.conn):
        reopened.init_schema()
        assert HOME.read(reopened.conn, 'tuning-session') == ['current', 18.]
        assert HOME.read(reopened.conn, 'vibe-session') == new_vibe
        if new_vibe is None:
            assert HOME.reference(reopened.conn, 'vibe-session') is None
    # Once recovered, neither marker can reappear in settings.
    for key in (vibe, ordinary):
        with conn:
            conn.execute('INSERT INTO settings VALUES (?,?)', (key, 'null'))
        with pytest.raises(MigrationError, match='Retired Home session'):
            migrate(conn)
        with conn:
            conn.execute('DELETE FROM settings WHERE key=?', (key,))


def test_file_failure_does_not_advance_migration_or_erase_source(document_database, monkeypatch):
    conn, _ = document_database
    with conn:
        conn.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('home_shown', '{"epoch":4,"signatures":[]}'))
    before = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
    prepare = fao.prepare
    def fail_home(path, content):
        if '.home-prepared' in str(path):
            raise OSError('Interrupted file publication')
        return prepare(path, content)
    with monkeypatch.context() as patch:
        patch.setattr(fao, 'prepare', fail_home)
        with pytest.raises(OSError, match='Interrupted'):
            migrate(conn)
    assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')] == before
    assert conn.execute("SELECT value FROM settings WHERE key='home_shown'").fetchone()[0] == '{"epoch":4,"signatures":[]}'
    assert HOME.reference(conn, 'offer-window') is None
    migrate(conn)
    assert HOME.read(conn, 'offer-window')['epoch'] == 4


def test_malformed_source_keeps_history_and_payload(document_database):
    conn, _ = document_database
    with conn:
        conn.execute('INSERT INTO settings VALUES (?,?)', ('listener_permanent_v2', '{broken'))
    count = conn.execute('SELECT count(*) FROM schema_changes').fetchone()[0]
    with pytest.raises(MigrationError, match='source settings were preserved'):
        migrate(conn)
    assert conn.execute('SELECT count(*) FROM schema_changes').fetchone()[0] == count
    assert conn.execute("SELECT value FROM settings WHERE key='listener_permanent_v2'").fetchone()[0] == '{broken'


def test_file_revisions_preserve_pinned_readers_rollback_and_retention(file_backed_store):
    store = file_backed_store
    with store.conn.atomic():
        first = HOME.write(store.conn, 'offer-window', {'epoch': 1})
    with store.read_snapshot() as snapshot:
        assert HOME.read(snapshot.store.conn, 'offer-window') == {'epoch': 1}
        with store.conn.atomic():
            second = HOME.write(store.conn, 'offer-window', {'epoch': 2})
        assert first != second
        assert HOME.read(snapshot.store.conn, 'offer-window') == {'epoch': 1}
        assert not snapshot.publish(lambda: pytest.fail('Accepted replaced document'), validate_inputs=True)
    with pytest.raises(RuntimeError, match='Interrupt'):
        with store.conn.atomic():
            HOME.write(store.conn, 'offer-window', {'epoch': 3})
            LISTENER.write(store.conn, 'replay', {'cursor': 100})
            raise RuntimeError('Interrupt')
    assert HOME.read(store.conn, 'offer-window') == {'epoch': 2}
    assert LISTENER.read(store.conn, 'replay') is None
    assert CollectionRetentionRepo(store).delete_receipts([second]) == 0
    assert record_path(HOME.directory(store.conn), second).is_file()


def test_document_collection_keeps_current_and_pinned_files(file_backed_store):
    store = file_backed_store
    root = HOME.directory(store.conn)
    work = Orphans([(root, HOME.domain)])
    collector = ManagedFileRetention(store, ManagedFileRetentionRepo(store), [(root, HOME.domain)], [])
    try:
        with store.conn.atomic():
            first = HOME.write(store.conn, 'offer-window', {'epoch': 1})
        with store.read_snapshot() as snapshot:
            assert HOME.read(snapshot.store.conn, 'offer-window') == {'epoch': 1}
            with store.conn.atomic():
                second = HOME.write(store.conn, 'offer-window', {'epoch': 2})
            paths = [record_path(root, identity) for identity in (first, second)]
            batch = [(root, HOME.domain, path, fao.read(path).info, None) for path in paths]
            assert collector._collect_batch(work, batch) == 0
            assert all(path.is_file() for path in paths)
        assert collector._collect_batch(work, batch) == 1
        assert not paths[0].exists() and paths[1].is_file()
        assert HOME.read(store.conn, 'offer-window') == {'epoch': 2}
    finally:
        collector.close()
        work.close()


def test_memory_document_owner_is_removed_when_store_closes():
    store = Store(':memory:')
    try:
        store.init_schema()
        with store.conn.atomic():
            HOME.write(store.conn, 'offer-window', {'epoch': 1})
        root = HOME.directory(store.conn)
        assert root.is_dir()
    finally:
        store.conn.close()
    assert not root.exists()


def test_companion_workspace_retains_exact_tracks_order_and_cleans_files():
    tracks = [{'recording_id': 1, 'title': 'First', 'nested': {'raw': '  exact  '}},
              {'recording_id': 2, 'title': 'Second', 'extra': [None, 3]}]
    with CompanionOrderingRepo.open() as repo:
        root = repo._root
        assert [row[1] for row in repo._conn.execute('PRAGMA table_info(tracks)')] == ['recording']
        repo.add_tracks(tracks)
        repo.add_scores([(8, 1, .3), (8, 2, .9), (9, 1, 1.)])
        assert list(repo.ranked(8)) == tracks[::-1]
        assert list(repo.ranked(9)) == tracks[:1]
    assert not root.exists()
