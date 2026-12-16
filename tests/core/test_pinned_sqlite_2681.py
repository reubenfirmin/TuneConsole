"""Regression guards for pinned SQLite 3.55.0 runtime across src, tests, and packaging (#2681)."""
import ast
from contextlib import closing
from pathlib import Path
import sqlite3 as stdlib_sqlite3
import sys

import pytest

from yt_playlist.core import sqlite as pinned_sqlite
from yt_playlist.core.db_diagnostics import DiagnosticConnection

ROOT = Path(__file__).resolve().parents[2]


def test_pinned_sqlite_version_matches_and_fails_fast_on_drift(monkeypatch):
    assert pinned_sqlite.sqlite_version == pinned_sqlite.PINNED_SQLITE_VERSION == '3.55.0'
    with pinned_sqlite.connect(':memory:') as conn:
        assert conn.execute('SELECT sqlite_version()').fetchone()[0] == '3.55.0'
        with pytest.raises(pinned_sqlite.OperationalError):
            conn.execute('SELECT stats_median(1)').fetchall()

    assert sys.modules.get('sqlite3') is stdlib_sqlite3
    assert sys.modules.get('sqlite3') is not pinned_sqlite

    monkeypatch.setattr(pinned_sqlite._sqlean, 'sqlite_version', '3.50.2')
    with pytest.raises(RuntimeError, match='Expected pinned SQLite 3.55.0, got 3.50.2'):
        pinned_sqlite.verify_sqlite_version()


def test_store_opens_on_pinned_sqlite_version(store):
    assert store.conn.execute('SELECT sqlite_version()').fetchone()[0] == pinned_sqlite.PINNED_SQLITE_VERSION


def test_no_direct_stdlib_sqlite3_imports_in_src():
    offenders = []
    for path in sorted((ROOT / 'src/yt_playlist').rglob('*.py')):
        if path.name == 'sqlite.py' and path.parent.name == 'core':
            continue
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(alias.name == 'sqlite3' for alias in node.names):
                offenders.append(f'{path.relative_to(ROOT)}:{node.lineno}')
            elif isinstance(node, ast.ImportFrom) and node.module == 'sqlite3':
                offenders.append(f'{path.relative_to(ROOT)}:{node.lineno}')
    assert offenders == [], f'Direct stdlib sqlite3 imports bypass core.sqlite: {offenders}'


def test_connection_exit_does_not_reenter_python_commit_or_rollback():
    calls = []

    class TrackedConnection(pinned_sqlite.Connection):
        def commit(self):
            calls.append('commit')
            return super().commit()

        def rollback(self):
            calls.append('rollback')
            return super().rollback()

    with closing(pinned_sqlite.connect(':memory:', factory=TrackedConnection)) as conn:
        conn.execute('CREATE TABLE items(value INTEGER)')
        with conn:
            conn.execute('INSERT INTO items VALUES (1)')
        assert calls == []
        with pytest.raises(ValueError, match='boom'):
            with conn:
                conn.execute('INSERT INTO items VALUES (2)')
                raise ValueError('boom')
        assert calls == []
        assert conn.execute('SELECT value FROM items').fetchall() == [(1,)]


def test_diagnostic_connection_exit_runs_finish_once(monkeypatch):
    finishes = []
    original_finish = DiagnosticConnection._finish

    def recorded_finish(self, sql, target, *args):
        finishes.append(sql)
        return original_finish(self, sql, target, *args)

    monkeypatch.setattr(DiagnosticConnection, '_finish', recorded_finish)

    with closing(pinned_sqlite.connect(':memory:', factory=DiagnosticConnection)) as conn:
        conn.execute('PRAGMA foreign_keys = ON')
        conn.execute('CREATE TABLE parent(id PRIMARY KEY)')
        conn.execute('CREATE TABLE child(parent REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)')

        with conn:
            conn.execute('INSERT INTO parent VALUES (1)')
            epoch_before_commit = conn._write_epoch
        assert finishes == ['COMMIT']
        assert conn._write_epoch == epoch_before_commit + 2

        finishes.clear()
        with pytest.raises(RuntimeError, match='abort'):
            with conn:
                conn.execute('INSERT INTO parent VALUES (2)')
                epoch_before_rollback = conn._write_epoch
                raise RuntimeError('abort')
        assert finishes == ['ROLLBACK']
        assert conn._write_epoch == epoch_before_rollback

        finishes.clear()
        with pytest.raises(pinned_sqlite.IntegrityError):
            with conn:
                conn.execute('INSERT INTO child VALUES (999)')
        assert finishes == ['COMMIT']
        conn.rollback()


def test_iterdump_works_when_stdlib_helper_omits_filter_kwarg(monkeypatch):
    original = pinned_sqlite._stdlib_iterdump
    monkeypatch.setattr(pinned_sqlite, '_ITERDUMP_SUPPORTS_FILTER', False)
    monkeypatch.setattr(pinned_sqlite, '_stdlib_iterdump', lambda conn: original(conn))

    with closing(pinned_sqlite.connect(':memory:')) as conn:
        conn.execute('CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT)')
        conn.execute("INSERT INTO items VALUES (1, 'alpha')")
        dumped = '\n'.join(conn.iterdump())

    assert 'CREATE TABLE items' in dumped
    assert "'alpha'" in dumped

    with pytest.raises(TypeError, match='Python 3.13'):
        with closing(pinned_sqlite.connect(':memory:')) as conn:
            list(conn.iterdump(filter='items'))


def test_backup_on_closed_connection_raises_programming_error_without_segfault():
    import subprocess
    import sys

    script = """
import pytest
from yt_playlist.core import sqlite as pinned_sqlite
from yt_playlist.core.db_handles import connect as handle_connect

for factory_connect, err_type in (
    (pinned_sqlite.connect, pinned_sqlite.ProgrammingError),
    (handle_connect, pinned_sqlite.ProgrammingError),
):
    src = factory_connect(':memory:')
    dst = factory_connect(':memory:')
    src.execute('CREATE TABLE t(x INTEGER)')
    src.close()
    with pytest.raises(err_type, match='closed'):
        src.backup(dst)
    dst.close()

    src = factory_connect(':memory:')
    dst = factory_connect(':memory:')
    dst.close()
    with pytest.raises(err_type, match='closed'):
        src.backup(dst)
    src.close()
"""
    result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
