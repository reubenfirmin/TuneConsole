"""Durable playlist identities: shared provider lists and account-specific system lists."""
SYSTEM_IDS = frozenset({'LM','SE'})


def key(account_id, provider_playlist_id):
    return f'@account:{account_id}:{provider_playlist_id}' if provider_playlist_id in SYSTEM_IDS else provider_playlist_id


def resolve(conn, provider_playlist_id, account_id=None):
    if provider_playlist_id is None:
        return None
    if provider_playlist_id.startswith('@playlist:'):
        if account_id is not None or not conn.execute(
                "SELECT 1 FROM playlist_scopes WHERE id=? AND kind='app'", (provider_playlist_id,)).fetchone():
            raise ValueError('Unknown app playlist reference')
        return provider_playlist_id
    if provider_playlist_id in SYSTEM_IDS:
        if account_id is None:
            owners = [r[0] for r in conn.execute('SELECT DISTINCT account_id FROM active_playlists '
                                                'WHERE provider_playlist_id=?', (provider_playlist_id,))]
            if len(owners)!=1:
                raise ValueError('Choose an account for this system playlist')
            account_id = owners[0]
        return key(account_id,provider_playlist_id)
    elif provider_playlist_id.startswith('@account:'):
        try:
            _,owner,remote = provider_playlist_id.split(':')
            owner = int(owner)
        except (ValueError,TypeError):
            raise ValueError('Invalid playlist reference') from None
        if remote not in SYSTEM_IDS or (account_id is not None and owner!=account_id):
            raise ValueError('Invalid playlist account')
        return key(owner,remote)
    elif provider_playlist_id.startswith('@legacy:'):
        if not conn.execute('SELECT 1 FROM playlist_scopes WHERE id=?', (provider_playlist_id,)).fetchone():
            raise ValueError('Unknown legacy playlist reference')
        return provider_playlist_id
    if account_id is not None:
        app = conn.execute('''
            SELECT s.id FROM playlist_scopes s JOIN playlists p ON p.playlist_scope_id=s.id
            WHERE s.kind='app' AND s.provider_playlist_id=? AND p.account_id=? AND p.is_current=1
            ORDER BY p.id LIMIT 1
        ''', (provider_playlist_id, account_id)).fetchone()
        if app is not None:
            return app[0]
    return provider_playlist_id


def ensure(conn, provider_playlist_id, account_id=None):
    playlist_scope_id = resolve(conn,provider_playlist_id,account_id)
    if conn.execute('SELECT 1 FROM playlist_scopes WHERE id=?', (playlist_scope_id,)).fetchone():
        return playlist_scope_id
    if playlist_scope_id.startswith('@account:'):
        _,owner,provider_playlist_id = playlist_scope_id.split(':')
        account_id,kind = int(owner),'account'
    else:
        account_id,kind = None,'shared'
    conn.execute('INSERT OR IGNORE INTO playlist_scopes(id,provider_playlist_id,account_id,kind) VALUES (?,?,?,?)',
                 (playlist_scope_id,provider_playlist_id,account_id,kind))
    return playlist_scope_id


_UNSET = object()


def require_scope_owner(conn, scope_id, account_id, *, is_current=1):
    from yt_playlist.core import sqlite as sqlite3
    if scope_id is None:
        return
    if not conn.execute(
        'SELECT 1 FROM playlist_scopes s WHERE s.id=? AND ('
        "(s.kind='app' AND s.account_id IS NULL) "
        "OR (?=0 AND (s.kind<>'account' OR s.account_id=?)) "
        "OR (s.kind='account' AND s.account_id=? AND s.provider_playlist_id IN ('LM','SE')) "
        "OR (s.kind='shared' AND s.account_id IS NULL AND s.provider_playlist_id NOT IN ('LM','SE')))",
        (scope_id, int(bool(is_current)), account_id, account_id),
    ).fetchone():
        raise sqlite3.IntegrityError('Playlist scope does not match its account and provider')


def require_active_item_owner(conn, playlist_id, *, has_recording):
    from yt_playlist.core import sqlite as sqlite3
    flag = 1 if has_recording else 0
    if not conn.execute(
        'SELECT 1 FROM playlists p WHERE p.id=? AND p.is_current=1 AND ('
        '(p.account_id IS NULL)=(?=1) OR (?=1 AND EXISTS('
        "SELECT 1 FROM playlist_scopes s WHERE s.id=p.playlist_scope_id AND s.kind IN ('app','shared'))))",
        (playlist_id, flag, flag),
    ).fetchone():
        raise sqlite3.IntegrityError('Playlist entry does not have an active owner')


def require_retire_empty(conn, playlist_id):
    from yt_playlist.core import sqlite as sqlite3
    if conn.execute('SELECT 1 FROM playlist_items WHERE playlist_id=? LIMIT 1', (playlist_id,)).fetchone():
        raise sqlite3.IntegrityError('Remove playlist tracks before retiring the membership')


def update_app_scope_provider(conn, scope_id, provider_playlist_id):
    from yt_playlist.core import sqlite as sqlite3
    row = conn.execute('SELECT kind,provider_playlist_id FROM playlist_scopes WHERE id=?', (scope_id,)).fetchone()
    if row is None or (
        provider_playlist_id != row[1]
        and not (row[0] == 'app' and (row[1] is None or provider_playlist_id is None))
    ):
        raise sqlite3.IntegrityError('Durable playlist scope identity is immutable')
    conn.execute('UPDATE playlist_scopes SET provider_playlist_id=? WHERE id=?', (provider_playlist_id, scope_id))


def require_membership_update(conn, playlist_id, *, new_id=_UNSET, new_scope_id=_UNSET,
                              new_account_id=_UNSET, new_is_current=_UNSET):
    from yt_playlist.core import sqlite as sqlite3
    row = conn.execute(
        'SELECT id,playlist_scope_id,account_id,is_current FROM playlists WHERE id=?',
        (playlist_id,),
    ).fetchone()
    if row is None:
        return
    old_id, old_scope, old_account, old_current = row
    target_id = old_id if new_id is _UNSET else new_id
    target_scope = old_scope if new_scope_id is _UNSET else new_scope_id
    target_account = old_account if new_account_id is _UNSET else new_account_id
    target_current = old_current if new_is_current is _UNSET else int(bool(new_is_current))
    allowed_account = target_account == old_account or (
        old_account is None
        and target_account is not None
        and conn.execute("SELECT 1 FROM playlist_scopes WHERE id=? AND kind='app'", (old_scope,)).fetchone() is not None
    )
    if target_id != old_id or target_scope != old_scope or not allowed_account or target_current > old_current:
        raise sqlite3.IntegrityError('Playlist membership identity is immutable')
    require_scope_owner(conn, target_scope, target_account, is_current=target_current)


def require_not_radio_retained(conn, scope_id):
    from yt_playlist.core import sqlite as sqlite3
    if conn.execute('SELECT 1 FROM playlist_scopes WHERE id=? AND radio_origin=1', (scope_id,)).fetchone():
        raise sqlite3.IntegrityError('Radio retains this playlist scope')
