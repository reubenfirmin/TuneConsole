"""An empty library has no current taste groups."""
from yt_playlist.core import sqlite as sqlite3


from yt_playlist.core import destination_schema
from yt_playlist.rec import group_viz
from yt_playlist.repos import live_group_queries


def test_current_flat_schema_starts_without_groups():
    conn = sqlite3.connect(':memory:')
    conn.execute('PRAGMA foreign_keys=ON')
    for statement in destination_schema.statements():
        conn.execute(statement)

    assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert live_group_queries.definitions(conn) == []
    assert group_viz.current_head(conn) is None
    assert live_group_queries.adjacent_groups(conn, 1) == []


