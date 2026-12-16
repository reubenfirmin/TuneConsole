"""Completed TV requests on the playlist membership they continued."""

from yt_playlist.repos.state_document_files import TV


DOCUMENT = 'continuations'
UNRESOLVED = 'tv_unresolved_continuations'


def _membership(conn, source):
    row = conn.execute('SELECT id FROM playlists WHERE id=?', (source,)).fetchone()
    return row[0] if row else None


def _load(conn):
    if not TV.available(conn):
        return []
    return list(TV.read(conn, DOCUMENT) or [])


def _store(conn, rows):
    if rows:
        TV.write(conn, DOCUMENT, list(rows))
    else:
        TV.clear(conn, DOCUMENT)


def _public_row(row):
    return {key: value for key, value in row.items() if key != 'membership'}


def entries(conn, membership):
    return [_public_row(row) for row in _load(conn) if row.get('membership') == membership]


def save(conn, membership, rows):
    kept = [row for row in _load(conn) if row.get('membership') != membership]
    kept.extend({**row, 'membership': membership} for row in rows)
    kept.sort(key=lambda row: int(row['id']))
    _store(conn, kept)


def header(conn, key, source):
    membership = _membership(conn, source)
    rows = _load(conn)
    for owner in dict.fromkeys((membership, None)):
        for row in rows:
            if row.get('membership') == owner and row['request_key'] == key:
                return _public_row(row)
    return None


def complete(conn, key, address, value, at, items, limit, previous):
    source, stream, request = address
    membership = _membership(conn, source)
    target = value['playlist_id']
    source_ref = membership
    target_ref = _membership(conn, target)
    rows = _load(conn)
    if previous is not None:
        if membership is not None and all(
            row['id'] != previous['id'] for row in rows if row.get('membership') == membership
        ):
            membership = None
        row = dict(previous)
    else:
        identity = max((int(row['id']) for row in rows), default=0) + 1
        row = dict(
            id=identity, request_key=key, source_playlist_id=source, source_ref=source_ref,
            source_resolution=None if source_ref else 'missing_playlist', input_stream=stream,
            request_id=request, target_stream=value['stream'], created_at=None,
        )
    row.update(
        membership=membership,
        status='complete', target_playlist_id=target, target_ref=target_ref,
        target_resolution=None if target_ref else 'missing_playlist', built_at=at, items=items,
    )
    rows = [existing for existing in rows if existing['id'] != row['id']] + [row]
    complete_ids = sorted(
        (int(existing['id']) for existing in rows if existing.get('status') == 'complete'),
        reverse=True,
    )
    evicted = set(complete_ids[limit:])
    if evicted:
        rows = [existing for existing in rows if int(existing['id']) not in evicted]
    rows.sort(key=lambda existing: int(existing['id']))
    _store(conn, rows)


def read_all(conn):
    rows = [row for row in _load(conn) if row.get('status') == 'complete']
    rows.sort(key=lambda row: int(row['id']))
    return (_public_row(row) for row in rows)


def present(conn):
    return any(row.get('status') == 'complete' for row in _load(conn))


def clear(conn):
    rows = _load(conn)
    if any(row.get('status') == 'pending' for row in rows):
        raise ValueError('Cannot replace unconfirmed TV creations')
    _store(conn, [])
