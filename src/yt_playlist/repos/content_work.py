"""Ordered content refreshes keyed by the captured recording identity."""
from yt_playlist.core.db_revisions import setting_reads
from yt_playlist.repos.worker_settings import increment_sql

PREFIX = 'content_pending:'
SEQUENCE = 'content_pending_serial'
PENDING = f"key GLOB '{PREFIX}*'"
REVISION = 'value->>1'
PAGE = 'SELECT identity_key,revision FROM content_refreshes ORDER BY position,identity_key LIMIT ?'
SERIAL = f"(SELECT CAST(value AS INTEGER) FROM settings WHERE key='{SEQUENCE}')"


def enqueue_sql(selection, *, bump=True):
    conflict = ("DO UPDATE SET value=json_set(value,'$[1]',(value->>1)+1)"
                if bump else 'DO NOTHING')
    return (f"INSERT INTO settings(key,value) SELECT '{PREFIX}'||pending.subject,json_array(NULL,1) "
            f'FROM (WITH subjects(subject) AS ({selection}) SELECT subject FROM subjects) pending '
            f'WHERE pending.subject IS NOT NULL ON CONFLICT(key) {conflict}')


def _queue(selection, bump):
    return (f'INSERT INTO content_refreshes(identity_key,bump) '
            f'SELECT subject,{int(bump)} FROM (WITH subjects(subject) AS ({selection}) SELECT subject FROM subjects) '
            'WHERE subject IS NOT NULL')


def enqueue(conn, keys, *, bump=True):
    conn.executemany(_queue('SELECT ?', bump), ((key,) for key in keys))


def for_recording(conn, recording, *, bump=True):
    conn.execute(_queue('SELECT identity_key FROM recordings WHERE id=?', bump), (recording,))


def pending(conn, limit):
    with setting_reads(conn, (SEQUENCE,)):
        return list(map(tuple, conn.execute(PAGE, (limit,))))


def count(conn):
    return conn.execute('SELECT count(*) FROM content_refreshes').fetchone()[0]


def acknowledge(conn, captured):
    changed = 0
    for key, revision in captured:
        changed += conn.execute('UPDATE recordings SET content_pending_position=NULL,content_pending_revision=NULL '
                                'WHERE identity_key=? AND content_pending_revision=?', (key, revision)).rowcount
        changed += conn.execute(f'DELETE FROM settings WHERE key=? AND {REVISION}=?', (PREFIX + key, revision)).rowcount
    if changed:
        conn.execute(increment_sql(SEQUENCE))


def rotate(conn, captured):
    for key, _revision in captured:
        conn.execute(increment_sql(SEQUENCE))
        conn.execute(f'UPDATE recordings SET content_pending_position={SERIAL} '
                     'WHERE identity_key=? AND content_pending_position IS NOT NULL', (key,))
        conn.execute(f"UPDATE settings SET value=json_set(value,'$[0]',{SERIAL}) WHERE key=?", (PREFIX + key,))
