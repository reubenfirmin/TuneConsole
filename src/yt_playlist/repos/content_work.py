"""Ordered content refreshes keyed by the captured recording identity."""
from yt_playlist.core import sqlite as sqlite3

PAGE = 'SELECT identity_key,revision FROM content_refreshes ORDER BY position,identity_key LIMIT ?'
REMOVE = 'DELETE FROM content_refresh_queue WHERE identity_key=? AND coalesce(revision,position)=?'


def _queue(selection, bump, *, direct=True):
    if not direct:
        return (
            f'INSERT INTO content_refreshes(identity_key,bump) '
            f'SELECT subject,{int(bump)} FROM (WITH subjects(subject) AS ({selection}) SELECT subject FROM subjects) '
            'WHERE subject IS NOT NULL'
        )
    conflict = 'DO UPDATE SET revision=excluded.position' if bump else 'DO NOTHING'
    return (
        f'INSERT INTO content_refresh_queue(identity_key) '
        f'SELECT subject FROM (WITH subjects(subject) AS ({selection}) SELECT subject FROM subjects) '
        f'WHERE subject IS NOT NULL ON CONFLICT(identity_key) {conflict}'
    )


def enqueue(conn, keys, *, bump=True):
    rows = [(key,) for key in keys]
    if not rows:
        return
    try:
        conn.executemany(_queue('SELECT ?', bump, direct=True), rows)
    except sqlite3.OperationalError as exc:
        if 'no such table: content_refresh_queue' not in str(exc):
            raise
        conn.executemany(_queue('SELECT ?', bump, direct=False), rows)


def for_recording(conn, recording, *, bump=True):
    try:
        conn.execute(_queue('SELECT identity_key FROM recordings WHERE id=?', bump, direct=True), (recording,))
    except sqlite3.OperationalError as exc:
        if 'no such table: content_refresh_queue' not in str(exc):
            raise
        conn.execute(_queue('SELECT identity_key FROM recordings WHERE id=?', bump, direct=False), (recording,))


def pending(conn, limit):
    return list(map(tuple, conn.execute(PAGE, (limit,))))


def count(conn):
    return conn.execute('SELECT count(*) FROM content_refreshes').fetchone()[0]


def acknowledge(conn, captured):
    conn.executemany(REMOVE, captured)


def rotate(conn, captured):
    """Move only the captured work to the tail within the caller's transaction."""
    for key, revision in captured:
        if conn.execute(REMOVE, (key, revision)).rowcount:
            conn.execute('INSERT INTO content_refresh_queue(identity_key,revision) VALUES(?,?)', (key, revision))
