"""Radio origins belong to playlist scopes, including unowned provider IDs."""

from yt_playlist.repos import playlist_scopes


def ids(conn):
    return [row[0] for row in conn.execute('SELECT DISTINCT provider_playlist_id FROM playlist_scopes '
        'WHERE radio_origin=1 AND provider_playlist_id IS NOT NULL ORDER BY 1')]


def mark_scope(conn, scope):
    changed = conn.execute('UPDATE playlist_scopes SET radio_origin=1 WHERE id=? AND radio_origin=0', (scope,)).rowcount
    if not changed and conn.execute('SELECT 1 FROM playlist_scopes WHERE id=?', (scope,)).fetchone() is None:
        raise ValueError('Unknown Radio playlist scope')


def remember(conn, provider_id, account_id=None):
    if not isinstance(provider_id, str) or not provider_id:
        raise ValueError('Radio origin requires a provider playlist ID')
    if account_id is None:
        matches = conn.execute('SELECT id FROM playlist_scopes WHERE provider_playlist_id=? LIMIT 2',
                               (provider_id,)).fetchall()
        if len(matches) == 1:
            return mark_scope(conn, matches[0][0])
    mark_scope(conn, playlist_scopes.ensure(conn, provider_id, account_id))
