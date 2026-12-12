"""Disposable complete rankings for album companions, with bounded read pages."""
from contextlib import contextmanager
import json
from pathlib import Path

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.sqlite_workspaces import open_workspace
from yt_playlist.core import fao, file_paths
from yt_playlist.core.sqlite_lifecycle import database_path


class CompanionOrderingRepo:
    def __init__(self, conn):
        self._conn = conn
        self._root = Path(database_path(conn)).parent / 'tracks'
        conn.execute('BEGIN')

    @classmethod
    @contextmanager
    def open(cls):
        with open_workspace('companion_ordering') as conn:
            yield cls(conn)

    def add_tracks(self, tracks):
        for track in tracks:
            recording = track['recording_id']
            self._conn.execute('INSERT INTO tracks VALUES (?)', (recording,))
            path = file_paths.sharded_id_path(recording, root=self._root, prefix=())
            try:
                fao.write(path, json.dumps(track, ensure_ascii=False, allow_nan=False).encode())
            except BaseException:
                self._conn.execute('DELETE FROM tracks WHERE recording=?', (recording,))
                raise

    def add_scores(self, rows):
        self._conn.executemany('INSERT INTO ranking VALUES (?,?,?)', rows)

    def ranked(self, album):
        cursor = self._conn.execute('SELECT t.recording FROM ranking r JOIN tracks t ON t.recording=r.recording '
                                   'WHERE r.album=? ORDER BY r.score DESC,r.recording', (album,))
        try:
            while rows := cursor.fetchmany(128):
                check_cancellable_work()
                for (recording,) in rows:
                    yield json.loads(fao.read(file_paths.sharded_id_path(
                        recording, root=self._root, prefix=())).bytes)
        finally:
            cursor.close()
