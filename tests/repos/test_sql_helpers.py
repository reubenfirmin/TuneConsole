"""Unit tests for shared SQLite placeholder and chunking helpers."""
from yt_playlist.core import sqlite as sqlite3
import pytest

from yt_playlist.core.sql import SQL_CHUNK_SIZE, chunked, fetch_in_chunks, in_placeholders


def test_in_placeholders_accepts_counts_and_collections():
    assert in_placeholders(0) == ''
    assert in_placeholders([]) == ''
    assert in_placeholders(1) == '?'
    assert in_placeholders(['a', 'b', 'c']) == '?,?,?'
    assert in_placeholders({1, 2}) == '?,?'
    with pytest.raises(ValueError):
        in_placeholders(-1)


def test_chunked_splits_sequences_and_iterables():
    assert list(chunked([])) == []
    assert list(chunked([1, 2, 3, 4, 5], 2)) == [[1, 2], [3, 4], [5]]
    assert list(chunked((i for i in range(5)), 3)) == [[0, 1, 2], [3, 4]]
    big = list(range(SQL_CHUNK_SIZE + 5))
    chunks = list(chunked(big))
    assert [len(c) for c in chunks] == [SQL_CHUNK_SIZE, 5]


def test_fetch_in_chunks_combines_prefix_and_suffix_bindings():
    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE items (kind TEXT, id INTEGER, active INTEGER)')
    conn.executemany(
        'INSERT INTO items VALUES (?, ?, ?)',
        [('song', i, i % 2) for i in range(10)],
    )
    rows = fetch_in_chunks(
        conn,
        'SELECT id FROM items WHERE kind=? AND id IN ({}) AND active=?',
        range(10),
        prefix=('song',),
        suffix=(1,),
        size=3,
    )
    assert [r[0] for r in rows] == [1, 3, 5, 7, 9]
    assert fetch_in_chunks(conn, 'SELECT id FROM items WHERE id IN ({})', []) == []
