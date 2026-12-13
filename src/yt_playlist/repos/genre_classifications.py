"""Current single genre selections, with explicit unresolved source labels."""
from yt_playlist.repos import catalog_metadata, genre_identity
from yt_playlist.repos.genre_contract import OWNERS, expression


def read(conn, table, subject):
    column = OWNERS[table]
    selected = expression('s')
    row = conn.execute(f'SELECT {selected} FROM {table} s WHERE {column}=?', (subject,)).fetchone()
    return row[0] if row is not None else None


def write(conn, table, subject, label):
    column = OWNERS[table]
    key, reason = genre_identity.resolve(conn, label)
    unresolved = label if key is None else None
    _write(conn, table, subject, key, unresolved)


def _write(conn, table, subject, key, unresolved):
    column = OWNERS[table]
    changed = conn.execute(f'UPDATE {table} SET genre_key=?,unresolved_genre=? WHERE {column}=? '
                 'AND (genre_key IS NOT ? OR unresolved_genre IS NOT ?)',
                 (key, unresolved, subject, key, unresolved)).rowcount
    if changed and table == 'recordings':
        catalog_metadata.refresh_recordings(conn, (subject,))
        from yt_playlist.repos import content_work, recommendation_invalidation
        content_work.for_recording(conn, subject)
        recommendation_invalidation.queue_refresh(conn)


def write_prepared(conn, table, subject, label, key):
    _write(conn, table, subject, key, label if key is None else None)


def write_evidence(conn, table, subject, value):
    """Project the captured identity, including a deliberately unresolved label.

    Replaying evidence is not a new alias lookup. Only an explicit genre merge
    follows a captured key to its current identity.
    """
    key = genre_identity.current_key(conn,value.genre_key) if value.genre_key is not None else None
    _write(conn,table,subject,key,value.selected() if key is None else None)


def copy_recording(conn, previous, target):
    """Transfer an unattributed selection without inventing new alias evidence."""
    key, raw = conn.execute('SELECT genre_key,unresolved_genre FROM recordings WHERE id=?',(previous,)).fetchone()
    _write(conn,'recordings',target,genre_identity.current_key(conn,key) if key is not None else None,raw)


def selected_label(conn, value):
    """Render selected evidence without modifying its immutable captured label."""
    if value.genre_key is not None:
        row = conn.execute('SELECT name FROM genre_catalog WHERE key=?',
                            (genre_identity.current_key(conn,value.genre_key),)).fetchone()
        if row is not None:
            return row[0]
    return value.selected()
