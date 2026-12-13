"""Retry state for 7-day temporary playlist cleanup, keyed by scope and account."""
import math

from yt_playlist.core.sql import in_placeholders
from yt_playlist.repos import playlist_scopes
from yt_playlist.repos.state_document_files import WORKERS


DOCUMENT = 'cleanup:playlists'


def _account_key(account):
    if type(account) is not int:
        raise ValueError('Cleanup requires a captured account ID')
    return str(account)


def _load(conn):
    if not WORKERS.available(conn):
        return {}
    return {scope: dict(entries) for scope, entries in (WORKERS.read(conn, DOCUMENT) or {}).items()}


def _store(conn, data):
    cleaned = {scope: entries for scope, entries in data.items() if entries}
    if cleaned:
        WORKERS.write(conn, DOCUMENT, cleaned)
    else:
        WORKERS.clear(conn, DOCUMENT)


def _entry(conn, account, remote):
    key = _account_key(account)
    data = _load(conn)
    if not data:
        return None
    for scope_id, in conn.execute('SELECT id FROM playlist_scopes WHERE provider_playlist_id=?', (remote,)):
        by_account = data.get(scope_id)
        if isinstance(by_account, dict) and key in by_account:
            return scope_id, by_account[key]
    return None


def read(conn, account, remote):
    entry = _entry(conn, account, remote)
    return dict(entry[1]) if entry else None


def _entries(conn):
    data = _load(conn)
    if not data:
        return ()
    scope_ids = list(data)
    scopes = dict(
        conn.execute(
            f'SELECT id,provider_playlist_id FROM playlist_scopes WHERE id IN ({in_placeholders(scope_ids)})',
            scope_ids,
        )
    )
    out = []
    for scope_id in sorted(data):
        remote = scopes.get(scope_id)
        if remote is None:
            continue
        for account_key, value in sorted(data[scope_id].items()):
            out.append((int(account_key), remote, dict(value)))
    return out


def states(conn):
    return {(account, remote): value for account, remote, value in _entries(conn)}


def deadlines(conn):
    return [(account, remote, value['next_retry_at']) for account, remote, value in _entries(conn)]


def save(conn, account, remote, value):
    key = _account_key(account)
    entry = _entry(conn, account, remote)
    if value is None:
        if entry:
            data = _load(conn)
            data.get(entry[0], {}).pop(key, None)
            _store(conn, data)
        return
    if not conn.execute('SELECT 1 FROM accounts WHERE id=?', (account,)).fetchone():
        raise ValueError('New cleanup attempts require their retained account')
    scope = entry[0] if entry else playlist_scopes.ensure(conn, remote, account)
    put(conn, scope, account, remote, value)


def put(conn, scope, account, remote, value):
    if (not isinstance(value, dict) or type(value.get('identity')) is not int
            or value['identity'] != account or value.get('ytm') != remote
            or not isinstance(remote, str) or not remote):
        raise ValueError('Cleanup state disagrees with its captured target')
    if (type(value.get('attempts')) is not int or value['attempts'] < 1
            or value.get('phase') not in (None, 'reconcile', 'backup', 'delete')
            or any(type(value.get(key)) not in (int, float) or not math.isfinite(value[key])
                   for key in ('last_attempt_at', 'next_retry_at'))):
        raise ValueError('Invalid playlist cleanup attempt')
    if not conn.execute(
        "SELECT 1 FROM playlist_scopes WHERE id=? AND provider_playlist_id=? AND (kind<>'account' OR account_id=?)",
        (scope, remote, account),
    ).fetchone():
        raise ValueError('Cleanup state requires its original playlist scope')
    data = _load(conn)
    data.setdefault(scope, {})[_account_key(account)] = dict(value)
    _store(conn, data)
