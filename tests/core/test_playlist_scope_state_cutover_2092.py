"""Verify playlist_scopes JSON cutover: revision triggers, cleanup dismissals/attempts and TV appends."""
from contextlib import closing
from dataclasses import replace
import json

import pytest

from tests.core.test_repository_publication_guards_2249 import install_publication_predecessor
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, playlist_scope_state_cutover as change, regular
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import append_work


def test_populated_playlist_scope_cutover_rolls_back_then_preserves_state_and_restart(tmp_path, monkeypatch):
    path = tmp_path / 'playlist-scopes.db'
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])

    attempt_shared = {
        'identity': 1,
        'ytm': 'PL_TEMP',
        'attempts': 2,
        'last_attempt_at': 120.0,
        'next_retry_at': 3720.0,
        'phase': 'delete',
        'failure_class': 'delete:RuntimeError::boom',
        'error': 'boom',
    }
    tv_checkpoints = [
        {
            'stream_token': 'stream-1',
            'request_id': 'req-1',
            'state': 'pending',
            'checkpoint': {
                'request_id': 'req-1',
                'state': 'pending',
                'at': 50.0,
                'before': ['vid-1'],
                'items': [{'video_id': 'vid-2', 'title': 'Two'}],
                'additions': [{'video_id': 'vid-2', 'title': 'Two'}],
            },
        },
        {
            'stream_token': 'stream-1',
            'request_id': 'req-0',
            'state': 'complete',
            'checkpoint': {'request_id': 'req-0', 'state': 'complete', 'items': []},
        },
    ]

    with closing(store.conn) as conn:
        install_publication_predecessor(store, boundary)
        with conn.atomic():
            account = conn.execute("INSERT INTO accounts(label,active,is_master) VALUES ('main',1,1)").lastrowid
            other = conn.execute("INSERT INTO accounts(label,active,is_master) VALUES ('other',1,0)").lastrowid
            rid = conn.execute("INSERT INTO recordings(identity_key) VALUES ('rec-1')").lastrowid
            sid = conn.execute(
                "INSERT INTO track_sources(recording_id,video_id,source_type) VALUES (?,'vid-1','youtube')",
                (rid,),
            ).lastrowid
            conn.execute(
                "INSERT INTO playlist_scopes(id,provider_playlist_id,kind,cleanup_dismissals,library_revisions,"
                "cleanup_attempts,tv_appends) VALUES ('PL_TEMP','PL_TEMP','shared',?,?,?,?)",
                (
                    json.dumps({'empty': 10.5, 'tiny': None}),
                    json.dumps({str(account): 4, str(other): 1}),
                    json.dumps({str(account): {**attempt_shared, 'identity': account}}),
                    json.dumps(tv_checkpoints),
                ),
            )
            conn.execute(
                "INSERT INTO playlist_scopes(id,provider_playlist_id,kind,cleanup_dismissals) "
                "VALUES ('PL_TINY','PL_TINY','shared',?)",
                (json.dumps({'tiny': 88.25}),),
            )
            pid = conn.execute(
                "INSERT INTO playlists(account_id,title,track_count,content_hash,playlist_scope_id,is_current) "
                "VALUES (?,'Temp',1,'hash-1','PL_TEMP',1)",
                (account,),
            ).lastrowid
            conn.execute(
                'INSERT INTO playlist_items(playlist_id,track_source_id,position) VALUES (?,?,0)',
                (pid, sid),
            )

        triggers_before = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))

        migration = regular.CHANGES[boundary]

        def interrupted(connection, context):
            migration.apply(connection, context)
            raise RuntimeError('interrupted scope cutover')

        with monkeypatch.context() as patch:
            patch.setattr(regular, 'CHANGES', (*regular.CHANGES[:boundary], replace(migration, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted scope cutover'):
                migrate(conn)

        assert json.loads(
            conn.execute("SELECT cleanup_dismissals FROM playlist_scopes WHERE id='PL_TEMP'").fetchone()[0]
        ) == {'empty': 10.5, 'tiny': None}
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == history

        store.init_schema()
        store._bind_repositories()

        assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == triggers_before - 14
        scope_cols = {row[1] for row in conn.execute('PRAGMA table_info(playlist_scopes)')}
        assert not ({'cleanup_dismissals', 'library_revisions', 'cleanup_attempts', 'tv_appends'} & scope_cols)
        assert {'empty_ignored_at', 'tiny_ignored_at'} <= scope_cols
        assert not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='index' AND name='ix_pending_playlist_cleanup'"
        ).fetchone()

        assert store.overlaps.get_cleanup_ignored() == {
            'empty': {'PL_TEMP'},
            'tiny': {'PL_TEMP', 'PL_TINY'},
        }
        assert conn.execute(
            "SELECT empty_ignored_at,tiny_ignored_at FROM playlist_scopes WHERE id='PL_TEMP'"
        ).fetchone()[:] == (10.5, 0.0)
        store.overlaps.unignore_cleanup('PL_TEMP', 'tiny')
        assert store.overlaps.get_cleanup_ignored() == {
            'empty': {'PL_TEMP'},
            'tiny': {'PL_TINY'},
        }

        expected_attempt = {**attempt_shared, 'identity': account}
        assert store.playlists.cleanup_attempts() == {(account, 'PL_TEMP'): expected_attempt}
        assert store.playlists.cleanup_retry_deadlines() == [(account, 'PL_TEMP', 3720.0)]
        assert store.playlists.cleanup_attempt(account, 'PL_TEMP') == expected_attempt
        assert append_work.entries(conn, 'PL_TEMP') == tv_checkpoints

        token = store.playlists.playlist_revision(account, 'PL_TEMP')
        assert token != 0
        assert store.playlists.playlist_revisions(account)['PL_TEMP'] == token
        assert store.playlists.playlist_revision(other, 'PL_TEMP') == 0
        assert 'PL_TEMP' not in store.playlists.playlist_revisions(other)
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()

    with closing(Store.open_current(path).conn) as conn:
        assert append_work.entries(conn, 'PL_TEMP') == tv_checkpoints


def test_invalid_stored_cleanup_dismissals_fail_closed(tmp_path):
    store = Store(tmp_path / 'invalid-dismissals.db')
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    with closing(store.conn) as conn:
        install_publication_predecessor(store, boundary)
        with conn.atomic():
            conn.execute(
                "INSERT INTO playlist_scopes(id,provider_playlist_id,kind,cleanup_dismissals) "
                "VALUES ('PL_BAD','PL_BAD','shared',?)",
                (json.dumps({'bogus': 1.0}),),
            )
        with pytest.raises(MigrationError, match='Invalid stored playlist cleanup dismissals'):
            migrate(conn)
        assert json.loads(
            conn.execute("SELECT cleanup_dismissals FROM playlist_scopes WHERE id='PL_BAD'").fetchone()[0]
        ) == {'bogus': 1.0}
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == boundary
