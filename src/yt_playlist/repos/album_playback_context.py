"""The pending deliberate album queue and its exact YouTube source occurrences."""
from yt_playlist.core.sqlite import IntegrityError

from yt_playlist.core import collection_recovery
from yt_playlist.repos import album_catalog as albums, playlist_scopes
from yt_playlist.core.playback_context_policy import pending_album
from yt_playlist.core.sql import in_placeholders
from yt_playlist.repos.state_document_files import PLAYBACK


COLUMNS = ('playback_account_id', 'playback_source_browse_id', 'playback_playlist_scope_id',
           'playback_opportunity_id', 'playback_action_id', 'playback_started_at',
           'playback_revision')
_ACTIVE = 'playback_revision IS NOT NULL'
_COLUMN_LIST = ','.join(COLUMNS)


@collection_recovery.pinned_read
def load(conn):
    return load_native(conn)


def load_native(conn):
    row = conn.execute(f'SELECT albums.id,{_COLUMN_LIST},s.provider_playlist_id FROM albums '
        'JOIN playlist_scopes s ON s.id=playback_playlist_scope_id '
        f'WHERE {_ACTIVE}').fetchone()
    if row is None:
        return None
    result = {'opportunity_id': row['playback_opportunity_id'], 'browse': row['playback_source_browse_id'],
              'playlist': row['provider_playlist_id'], 'at': row['playback_started_at']}
    if row['playback_action_id'] is not None:
        result['action_id'] = row['playback_action_id']
    if row['playback_account_id'] is not None:
        result['account_id'] = row['playback_account_id']
    videos = PLAYBACK.read(conn, f"album:{row['id']}")
    if videos is not None:
        result['videos'] = videos
    return result


def put(conn, value):
    value = pending_album(value)
    album = albums.observe(conn, value['browse']) if value is not None else None
    put_native(conn, value, album)


def put_native(conn, value, album):
    with conn.atomic(join=True):
        if value is None:
            _clear(conn)
            return
        conn.execute('UPDATE albums SET playback_revision=playback_revision WHERE 0')
        current = conn.execute(f'SELECT id,playback_revision FROM albums WHERE {_ACTIVE}').fetchone()
        scope = playlist_scopes.ensure(conn, value['playlist'], value.get('account_id'))
        if current and current['id'] != album:
            _clear(conn)
        values = (value.get('account_id'), value['browse'], scope, value['opportunity_id'], value.get('action_id'),
                  value['at'],
                  current['playback_revision'] + 1 if current else 1)
        _set(conn, album, values)
        if 'videos' in value:
            PLAYBACK.write(conn, f'album:{album}', value['videos'])
        else:
            PLAYBACK.clear(conn, f'album:{album}')


def _clear(conn):
    for identity, in conn.execute(f'SELECT id FROM albums WHERE {_ACTIVE}'):
        PLAYBACK.clear(conn, f'album:{identity}')
    assignments = ','.join(f'{column}=NULL' for column in COLUMNS)
    conn.execute(f'UPDATE albums SET {assignments} WHERE {_ACTIVE}')


def require_playback_scope(conn, account_id, scope_id):
    if not conn.execute(
        "SELECT 1 FROM playlist_scopes s WHERE s.id=? "
        "AND (s.kind='shared' OR (s.kind='account' AND s.account_id=?))",
        (scope_id, account_id),
    ).fetchone():
        raise IntegrityError('Album playback playlist belongs to another account')


def require_no_pending_playback(conn, album_id):
    if conn.execute(f'SELECT 1 FROM albums WHERE id=? AND {_ACTIVE}', (album_id,)).fetchone():
        raise IntegrityError('Album still owns pending playback')


def _set(conn, album, values):
    if values[-1] is not None:
        require_playback_scope(conn, values[0], values[2])
    placeholders = in_placeholders(COLUMNS)
    result = conn.execute(f'UPDATE albums SET ({_COLUMN_LIST})=({placeholders}) WHERE id=?', (*values, album))
    if not result.rowcount:
        raise IntegrityError('Pending playback requires an existing album')


def move_native(conn, retired, target):
    values = conn.execute(f'SELECT {_COLUMN_LIST} FROM albums WHERE id=? AND {_ACTIVE}', (retired,)).fetchone()
    if values is not None:
        videos = PLAYBACK.read(conn, f'album:{retired}')
        _clear(conn)
        _set(conn, target, values)
        if videos is not None:
            PLAYBACK.write(conn, f'album:{target}', videos)


def bind_native(conn, pending, account_id):
    for scope_id, in conn.execute(
        'SELECT playback_playlist_scope_id FROM albums '
        f'WHERE {_ACTIVE} AND playback_account_id IS NULL AND playback_opportunity_id=? '
        'AND playback_started_at=? AND playback_action_id IS ?',
        (pending['opportunity_id'], pending['at'], pending.get('action_id')),
    ):
        require_playback_scope(conn, account_id, scope_id)
    conn.execute('UPDATE albums SET playback_account_id=?,playback_revision=playback_revision+1 '
        f'WHERE {_ACTIVE} AND playback_account_id IS NULL AND playback_opportunity_id=? '
        'AND playback_started_at=? AND playback_action_id IS ?',
        (account_id, pending['opportunity_id'], pending['at'], pending.get('action_id')))
