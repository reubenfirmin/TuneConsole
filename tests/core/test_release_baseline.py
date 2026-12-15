"""Exercise startup and offline recovery on the released SQLite layout."""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import shutil
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.genre_catalog_support import bound_catalog
from yt_playlist.core import destination_schema
from yt_playlist.core.migrations import MigrationError, migrate, rebuild_history, registry, regular, runner, schema_bootstrap
from yt_playlist.composition.store import Store
from yt_playlist.repos.state_document_files import HISTORY, PROVIDERS


def test_release_upgrade_retains_rows_and_applied_history(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'released.db')
    with closing(store.conn) as conn:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            schema_bootstrap.install_release(conn, 1.)
            conn.execute("INSERT INTO settings VALUES ('retained-setting','original')")
            conn.execute("INSERT INTO settings VALUES ('home_shown',?)",
                         (json.dumps({'epoch': 1, 'signatures': ['seen'], 'built_at': 1}),))
            conn.executemany('INSERT INTO settings VALUES (?,?)', (
                ('rec_group_shadow', '0'), ('rec_group_serving', 'legacy'),
            ))
            conn.execute('INSERT INTO settings VALUES (?,?)', (rebuild_history.KEY, '{"schema_changes":[]}'))
            conn.execute('UPDATE schema_migrations SET applied_at=version+0.25')
            conn.execute("INSERT INTO recordings(identity_key,title,created_at) VALUES ('retained','Song',1)")
        numbered_history = [list(row) for row in conn.execute('SELECT * FROM schema_migrations ORDER BY version')]
        regular_history = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
        assert len(regular_history) == destination_schema.RELEASE_CHANGE

        store.init_schema()

        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='schema_migrations'").fetchone()
        assert store.onboarding_progress.read()['setup_complete']
        assert store.settings.get_setting(rebuild_history.KEY) is None
        assert HISTORY.read(conn, 'previous') == {
            'schema_changes': [], rebuild_history.NUMBERED_ARCHIVE: numbered_history,
        }
        applied = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
        assert applied[:len(regular_history)] == regular_history
        assert [(row[0], row[1]) for row in applied[len(regular_history):]] == [
            (change.version, change.name) for change in regular.CHANGES[destination_schema.RELEASE_CHANGE:]]
        assert conn.execute("SELECT title FROM recordings WHERE identity_key='retained'").fetchone()[0] == 'Song'
        assert store.settings.get_setting('retained-setting') == 'original'
        assert store.settings.get_setting('rec_group_shadow') is None
        assert store.settings.get_setting('rec_group_serving') is None
        assert not store.activity_paused
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
        receipt_lookup = [detail for _, _, _, detail in conn.execute(
            'EXPLAIN QUERY PLAN DELETE FROM recommendation_pools WHERE id=?', (1,))]
        assert any('recommendation_candidates' in detail and 'SEARCH' in detail for detail in receipt_lookup)
        assert 'SCAN collection_file_writes' not in receipt_lookup
        store.settings.set_setting('continuing-write', 'accepted')
        assert store.settings.get_setting('continuing-write') == 'accepted'

    with closing(Store(store._db_path).conn) as restarted:
        migrate(restarted)
        assert [tuple(row) for row in restarted.execute('SELECT * FROM schema_changes ORDER BY version')] == applied
        with closing(sqlite3.connect(tmp_path / 'retired-history-backup.db')) as backup:
            restarted.backup(backup)
            shutil.copytree(HISTORY.directory(restarted), HISTORY.directory(backup))
            migrate(backup)
            assert HISTORY.read(backup, 'previous') == {
                'schema_changes': [], rebuild_history.NUMBERED_ARCHIVE: numbered_history,
            }


def test_release_upgrade_keeps_paid_attempts_and_unlinks_recommendation_history(tmp_path, monkeypatch):
    from yt_playlist.repos import album_catalog

    bound_catalog(monkeypatch)
    configuration = {'model': 'previous-model'}
    previous_key = hashlib.sha256(b'["album-description-policy-1",{"model":"previous-model"}]').hexdigest()
    ready = {'status': 'ready', 'description': 'Saved album prose.', 'model': 'previous-model'}
    store = Store(tmp_path / 'paid-release.db')
    with closing(store.conn) as conn:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            schema_bootstrap.install_release(conn, 1)
            root = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='album_description_requests'").fetchone()[0]
            conn.execute('INSERT INTO recommendation_policies(version,configuration_filename,content_digest,'
                         'byte_size,configuration_offset,created_at) VALUES (?,?,?,1,0,1)',
                         (previous_key, 'previous-policy.fao', '0' * 64))
            album_ids = [album_catalog.observe(conn, browse, title=browse, artist='Artist')
                         for browse in ('saved', 'ambiguous', 'retry', 'new')]
            conn.executemany('INSERT INTO album_description_requests(id,album_id,request_key,policy_version,'
                'resolution_status,status,claim_token,credential_key,authorized_at,attempt_count,created_at,updated_at,'
                'outcome_json,result_created_at,result_order) VALUES (?,?,?,?,\'resolved\',?,?,?,?,1,10,10,?,?,?)', [
                    (20, album_ids[0], 'old-success', previous_key, 'ready', None, 'key', 10, json.dumps(ready), 10, 1),
                    (21, album_ids[1], 'old-uncertain', previous_key, 'uncertain', 'retained-token', 'key', 10, None, None, None),
                    (22, album_ids[2], 'old-retry', previous_key, 'paused', None, 'key', None, None, None, None),
                ])
            conn.execute('INSERT INTO album_description_requests(id,request_key,resolution_status,legacy_identity,'
                'status,created_at,updated_at,outcome_json,result_created_at,result_order) '
                "VALUES (23,'old-unresolved','legacy_unresolved','legacy-album','ready',10,10,?,10,2)",
                (json.dumps(ready),))
            conn.executemany('INSERT INTO album_description_requests(usage_id,request_id,attempt_number,'
                'reservation_key,provider,period,usage_kind,units,created_at) '
                "VALUES (?,?,1,?,'deepseek',0,'requests',1,10)",
                [(i, request, f'old-usage-{i}') for i, request in enumerate((20, 21, 22), start=1)])
        rows = [dict(row) for row in conn.execute('SELECT * FROM album_description_requests ORDER BY id')]

        migrate(conn)
        assert conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='album_description_requests'").fetchone()[0] == root
        store.init_schema()
        assert conn.execute('PRAGMA auto_vacuum').fetchone()[0] == 2
        current = [dict(row) for row in conn.execute('SELECT * FROM album_description_requests ORDER BY id')]
        for before, after in zip(rows, current, strict=True):
            before['prompt_key'] = before.pop('policy_version')
            raw = before.pop('outcome_json')
            assert after.pop('outcome_status') == (json.loads(raw).get('status') if raw else None)
            assert after == before
            if raw:
                assert PROVIDERS.read(conn, f"description:{before['id']}") == json.loads(raw)
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'

        # Retiring policy storage must leave paid requests and their accounting usable.
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='recommendation_policies'").fetchone()
        owner = store.album_descriptions
        assert owner.cached(album_ids[0], configuration) == ready
        assert owner.claim(album_ids[0], {'model': 'next-model'}, 'key', 0, 100) == {'status': 'cached', 'record': ready}
        assert owner.result(23) == ready
        assert owner.claim(album_ids[1], configuration, 'key', 5, 100) == {'status': 'uncertain'}
        assert owner.repository.request(21)['claim_token'] == 'retained-token'
        assert owner.requests_today(100) == 3
        retry = owner.claim(album_ids[2], configuration, 'key', 4, 100)
        assert (retry['status'], retry['request_id'], retry['attempt']) == ('reserved', 22, 2)
        assert owner.finish(retry['request_id'], retry['token'], {'status': 'paused'}, 101)
        assert owner.claim(album_ids[3], configuration, 'key', 4, 101)['status'] == 'daily_limit'
        new = owner.claim(album_ids[3], configuration, 'key', 4, 86401)
        assert new['status'] == 'reserved'
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='recommendation_policies'").fetchone()

    with closing(Store(store._db_path).conn) as restarted:
        migrate(restarted)
        assert restarted.execute("SELECT 1 FROM schema_changes WHERE name='album_description_attempts'").fetchone()
        assert not restarted.execute('PRAGMA foreign_key_check').fetchall()


def test_startup_checks_the_live_schema_when_reusing_a_connection(tmp_path):
    store = Store(tmp_path / 'validation.db')
    with closing(store.conn):
        store.init_schema()
        store.init_schema()
        with store.conn.atomic():
            store.conn.execute('DROP VIEW active_playlists')

        with pytest.raises(MigrationError, match='Missing current view: active_playlists'):
            store.init_schema()


def test_interrupted_numbered_history_retirement_can_retry(tmp_path, monkeypatch):
    with closing(Store(tmp_path / 'interrupted.db').conn) as conn:
        conn.execute('BEGIN IMMEDIATE')
        schema_bootstrap.install_release(conn, 1.)
        conn.commit()
        index = regular.NUMBERED_RETIREMENT_CHANGE - 1
        before = list(conn.iterdump())
        retirement = regular.CHANGES[index]
        assert retirement.name == rebuild_history.NUMBERED_RETIREMENT

        def interrupt_after_drop(db, context):
            retirement.apply(db, context)
            raise InterruptedError('interrupted numbered history retirement')

        with monkeypatch.context() as interrupted:
            interrupted.setattr(regular, 'CHANGES', regular.CHANGES[:index] + (
                replace(retirement, apply=interrupt_after_drop),) + regular.CHANGES[index + 1:])
            with pytest.raises(InterruptedError, match='interrupted numbered history retirement'):
                migrate(conn)
        assert list(conn.iterdump()) == before

        migrate(conn)
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='schema_migrations'").fetchone()
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == len(regular.CHANGES)


@pytest.mark.parametrize('corruption', [
    "UPDATE schema_migrations SET name='wrong' WHERE version=31",
    'DELETE FROM schema_migrations WHERE version=15',
    f"INSERT INTO schema_migrations VALUES ({runner.RELEASE_VERSION + 1},'future',1)",
    'DROP TABLE schema_migrations',
])
def test_invalid_numbered_release_history_rejected_without_reset(corruption):
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('BEGIN IMMEDIATE')
        schema_bootstrap.install_release(conn, 1.)
        conn.execute(corruption)
        conn.commit()
        before = list(conn.iterdump())
        with pytest.raises(MigrationError):
            migrate(conn)
        assert list(conn.iterdump()) == before


def test_older_database_is_rejected_without_reinitializing_its_data():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,name TEXT NOT NULL,applied_at REAL NOT NULL)')
        original = [[item.version, item.name, item.version + 0.25] for item in registry.MIGRATIONS[:33]]
        conn.executemany('INSERT INTO schema_migrations VALUES (?,?,?)', original)
        conn.commit()

        before = list(conn.iterdump())
        with pytest.raises(MigrationError, match='predates the v0.1.21 schema baseline'):
            migrate(conn)
        assert list(conn.iterdump()) == before
