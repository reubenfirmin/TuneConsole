"""Disposable ordering owns disk files, bounded cursors and cancellation cleanup."""
from contextlib import closing, nullcontext
from functools import partial
from pathlib import Path
from yt_playlist.core import sqlite as sqlite3
from tempfile import TemporaryDirectory

import pytest

from yt_playlist.core import sqlite_workspaces
from yt_playlist.core.activity import WorkClosing, cancellable_work
from yt_playlist.core.migrations.workspace_schema import SCHEMAS
from yt_playlist.repos.group_ordering import GroupOrderingRepo


@pytest.mark.parametrize('name', SCHEMAS)
def test_shipped_workspace_matches_its_migration_definition(name):
    objects = "SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name"
    with closing(sqlite3.connect(':memory:')) as expected, sqlite_workspaces.open_workspace(name) as actual:
        for statement in SCHEMAS[name]:
            expected.execute(statement)
        assert actual.execute(objects).fetchall() == expected.execute(objects).fetchall()
        assert actual.execute('PRAGMA quick_check').fetchone() == ('ok',)


@pytest.mark.parametrize('exit_kind', ['complete', 'early', 'cancel'])
def test_private_disk_storage_closes_and_removes_files(tmp_path, monkeypatch, exit_kind):
    monkeypatch.setattr(sqlite_workspaces, 'TemporaryDirectory', partial(TemporaryDirectory, dir=tmp_path))
    opened = {}

    def use_storage():
        with GroupOrderingRepo.open() as repo:
            conn = repo._conn
            path = Path(conn.execute('PRAGMA database_list').fetchone()[2])
            opened.update(conn=conn, path=path)
            assert path.is_file() and path.parent.parent == tmp_path
            assert conn.execute('PRAGMA cache_size').fetchone()[0] == -1024
            assert conn.execute('PRAGMA mmap_size').fetchone()[0] == 0
            repo.add([(1, 'a', 'Artist', 'Album', 0, .7)])
            rows = repo.ranked()
            assert next(rows)['key'] == 'a'
            rows.close()
            if exit_kind == 'early':
                return
            if exit_kind == 'cancel':
                raise WorkClosing('controlled cancellation')
            conn.commit()

    expected = pytest.raises(WorkClosing) if exit_kind == 'cancel' else nullcontext()
    with expected:
        use_storage()
    conn, path = opened['conn'], opened['path']
    assert not path.parent.exists() and not list(tmp_path.iterdir())
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        conn.execute('SELECT 1')


def test_ordered_cursor_checks_cancellation_at_the_next_page():
    with GroupOrderingRepo.open() as repo:
        repo.add([(i, str(i), '', '', 0, .5) for i in range(300)])
        rows = repo.ranked()
        assert [next(rows)['key'] for _ in range(128)] == [str(i) for i in range(128)]
        stopped = False
        with cancellable_work(lambda: stopped):
            stopped = True
            with pytest.raises(WorkClosing):
                next(rows)
            stopped = False
        # The cancelled iterator released its cursor; the repository is still usable.
        repo._conn.execute('DROP TABLE ordering')


def test_group_ordering_prefers_exact_fit_then_taste_and_stable_pool_rank():
    with GroupOrderingRepo.open() as repo:
        repo.add([(0, 'weak-fit', '', '', -10, .1),
                  (1, 'low-taste', '', '', -.2, .101),
                  (3, 'later-tie', '', '', -.9, .101),
                  (2, 'earlier-tie', '', '', -.9, .101),
                  (4, 'zero', '', '', -2, 0),
                  (5, 'unscored', '', '', -3, None)])
        assert [row['key'] for row in repo.ranked()] == [
            'earlier-tie', 'later-tie', 'low-taste', 'weak-fit', 'zero', 'unscored']
