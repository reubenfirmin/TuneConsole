"""Disposable disk-backed ordering for a bounded group selection session."""
from contextlib import contextmanager
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.sqlite_workspaces import open_workspace


class GroupOrderingRepo:
    def __init__(self, conn):
        self._conn = conn
        conn.row_factory = sqlite3.Row

    @classmethod
    @contextmanager
    def open(cls):
        with open_workspace('group_ordering') as conn:
            yield cls(conn)

    def clear(self):
        self._conn.execute('DELETE FROM ordering')

    def add(self, rows):
        self._conn.executemany('INSERT INTO ordering VALUES (?,?,?,?,?,?)', rows)

    def ranked(self):
        cursor = self._conn.execute('SELECT * FROM ordering ORDER BY fit DESC,taste,rank')
        try:
            while batch := cursor.fetchmany(128):
                check_cancellable_work()
                yield from batch
        finally:
            cursor.close()
