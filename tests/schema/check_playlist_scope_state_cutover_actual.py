"""Verify actual-library playlist_scopes JSON cutover: revision triggers, cleanup dismissals/attempts and TV appends."""
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, playlist_scope_state_cutover as change, regular
from yt_playlist.repos import append_work


def test_installed_playlist_scope_state_migrates_and_reopens(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    with closing(store.conn) as conn:
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))

        dismissals_before: dict[str, set[str]] = {}
        for scope_id, raw in conn.execute(
            "SELECT id,cleanup_dismissals FROM playlist_scopes WHERE cleanup_dismissals<>'{}'"
        ):
            for category in json.loads(raw):
                dismissals_before.setdefault(category, set()).add(scope_id)

        attempts_before = {}
        for scope_id, remote, raw in conn.execute(
            "SELECT id,provider_playlist_id,cleanup_attempts FROM playlist_scopes WHERE cleanup_attempts<>'{}'"
        ):
            for account_key, entry in json.loads(raw).items():
                if remote is not None:
                    attempts_before[(int(account_key), remote)] = entry

        tv_appends_before = {
            scope_id: json.loads(raw)
            for scope_id, raw in conn.execute(
                'SELECT id,tv_appends FROM playlist_scopes WHERE tv_appends IS NOT NULL'
            )
            if json.loads(raw)
        }
        accounts = [row[0] for row in conn.execute('SELECT id FROM accounts ORDER BY id')]
        scope_count_before = conn.execute('SELECT count(*) FROM playlist_scopes').fetchone()[0]
        triggers_before = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]

        with monkeypatch.context() as cutover:
            cutover.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
            store.init_schema()
            triggers_after = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
            assert triggers_after == triggers_before - 14
            assert conn.execute('SELECT count(*) FROM playlist_scopes').fetchone()[0] == scope_count_before
            scope_cols = {row[1] for row in conn.execute('PRAGMA table_info(playlist_scopes)')}
            assert not ({'cleanup_dismissals', 'library_revisions', 'cleanup_attempts', 'tv_appends'} & scope_cols)
            assert {'empty_ignored_at', 'tiny_ignored_at'} <= scope_cols
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()

        store.init_schema()
        store._bind_repositories()

        assert store.overlaps.get_cleanup_ignored() == dismissals_before
        assert store.playlists.cleanup_attempts() == attempts_before
        tv_appends_after = {
            scope_id: append_work.entries(conn, scope_id)
            for scope_id in tv_appends_before
        }
        assert tv_appends_after == tv_appends_before

        revisions_checked = 0
        for account in accounts:
            by_scope = store.playlists.playlist_revisions(account)
            for scope_id, provider_id in conn.execute(
                'SELECT DISTINCT p.playlist_scope_id,s.provider_playlist_id '
                'FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id '
                "WHERE p.account_id=? AND s.provider_playlist_id IS NOT NULL "
                "AND (p.is_current=1 OR s.kind IN ('shared','account')) LIMIT 25",
                (account,),
            ):
                if store.playlists.playlist_reference(provider_id, account) != scope_id:
                    continue
                assert scope_id in by_scope
                assert store.playlists.playlist_revision(account, provider_id) == by_scope[scope_id]
                revisions_checked += 1
        assert revisions_checked > 0
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()

        report.update(
            scopes_checked=scope_count_before,
            dismissal_categories_compared={k: len(v) for k, v in dismissals_before.items()},
            cleanup_attempts_compared=len(attempts_before),
            tv_append_scopes_compared=len(tv_appends_before),
            revisions_checked=revisions_checked,
            triggers_before=triggers_before,
            triggers_after=triggers_after,
        )

    reopened = Store(path)
    with closing(reopened.conn) as conn:
        reopened.init_schema()
        assert reopened.overlaps.get_cleanup_ignored() == dismissals_before
        assert reopened.playlists.cleanup_attempts() == attempts_before
        report['schema_changes'] = conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
    report_file('playlist-scope-state-cutover.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
