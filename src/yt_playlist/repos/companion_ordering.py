"""Disposable complete rankings for album companions, with bounded read pages."""
from contextlib import contextmanager
import json

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.sqlite_workspaces import open_workspace


class CompanionOrderingRepo:
    def __init__(self, conn):
        self._conn = conn
        conn.execute('BEGIN')

    @classmethod
    @contextmanager
    def open(cls):
        with open_workspace('companion_ordering') as conn:
            yield cls(conn)

    def add_tracks(self, tracks):
        self._conn.executemany('INSERT INTO tracks VALUES (?,?)',
            ((track['recording_id'], json.dumps(track)) for track in tracks))

    def add_scores(self, rows):
        self._conn.executemany('INSERT INTO ranking VALUES (?,?,?)', rows)

    def ranked(self, album):
        cursor = self._conn.execute('SELECT t.metadata FROM ranking r JOIN tracks t ON t.recording=r.recording '
                                   'WHERE r.album=? ORDER BY r.score DESC,r.recording', (album,))
        try:
            while rows := cursor.fetchmany(128):
                check_cancellable_work()
                yield from (json.loads(row[0]) for row in rows)
        finally:
            cursor.close()
