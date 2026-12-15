"""Verified playback on response receipts and the bounded publication handoff."""
import math
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core.sql import in_placeholders
from yt_playlist.repos import playlist_scopes
from yt_playlist.repos.state_document_files import PLAYBACK


KEY = 'choice_playback_pending'
DOCUMENT = 'choice-playback-pending'
ORDER = ('account_id', 'playlist_scope_id', 'video_id')
SELECTED = "kind='listening-evidence' AND selected=1 AND playback_account_id IS NOT NULL"
COORDINATES = ('playback_account_id', 'playback_scope_id', 'playback_video_id', 'playback_at')


def _scope_account(playlist, account_id):
    # App playlist IDs already identify their scope. The account remains a
    # separate coordinate of the observed playback, including on shared scopes.
    return None if playlist.startswith('@playlist:') else account_id


def pending(conn):
    if not PLAYBACK.available(conn):
        return []
    return list(PLAYBACK.read(conn, DOCUMENT) or [])


def save(conn, rows):
    if rows:
        PLAYBACK.write(conn, DOCUMENT, list(rows))
    else:
        PLAYBACK.clear(conn, DOCUMENT)


def coordinates(record):
    details = record.get('details') or {}
    account, playlist, video, at = (details.get('account_id'), details.get('playlist'),
                                    details.get('video_id'), record.get('at'))
    if (record.get('kind') in {'start', 'experience'} and not details.get('kind')
            and type(account) is int and isinstance(playlist, str) and playlist
            and isinstance(video, str) and video and type(at) in (int, float) and math.isfinite(at)):
        return account, playlist, video, at
    return None


def attach(conn, identity, record):
    account, playlist, video, at = coordinates(record)
    if not conn.execute('SELECT 1 FROM accounts WHERE id=?', (account,)).fetchone():
        return
    scope = playlist_scopes.ensure(conn, playlist, _scope_account(playlist, account))
    changed = conn.execute(f"""UPDATE collection_file_writes SET ({','.join(COORDINATES)})=(?,?,?,?)
        WHERE kind='listening-evidence' AND selected=1 AND file_address=? AND receipt_subkind='response'""",
        (account, scope, video, at, identity)).rowcount
    if changed != 1:
        return
    current = pending(conn)
    remaining = [row for row in current if (
        row['account_id'], row['playlist_scope_id'], row['video_id'], row['bound_at'],
        row['opportunity_id'], row['option_id']
    ) != (account, scope, video, at, record['opportunity_id'], record['option_id'])]
    if remaining != current:
        save(conn, remaining)


def insert(conn, account_id, playlist, video, opportunity, option, now, *, before, limit, response_id=None):
    scope = playlist_scopes.ensure(conn, playlist, _scope_account(playlist, account_id))
    owner = conn.execute("SELECT 1 FROM accounts a JOIN playlist_scopes s ON s.id=? "
        "JOIN track_sources y ON y.video_id=? WHERE a.id=? AND (s.kind IN ('app','shared') OR s.account_id=a.id)",
        (scope, video, account_id)).fetchone()
    if owner is None or opportunity is None or option is None or not math.isfinite(now):
        raise sqlite3.IntegrityError('Playback binding requires an account, playlist scope, YouTube source and choice')
    if response_id is not None and conn.execute(f"""SELECT 1 FROM collection_file_writes WHERE {SELECTED}
        AND receipt_subkind='response' AND owner_id=? AND playback_account_id=? AND playback_scope_id=?
        AND playback_video_id=? AND playback_at=?""", (str(response_id), account_id, scope, video, now)).fetchone():
        return
    identity = (account_id, scope, video)
    rows = [row for row in pending(conn)
            if before <= row['bound_at'] <= now and tuple(row[key] for key in ORDER) != identity]
    rows.append(dict(account_id=account_id, playlist_scope_id=scope, video_id=video,
                     opportunity_id=str(opportunity), option_id=str(option), bound_at=now))
    rows.sort(key=lambda row: (-row['bound_at'], *(row[key] for key in ORDER)))
    save(conn, rows[:max(0, limit)])


def lookup(conn, account_id, playlist, video, *, before, through):
    scope = playlist_scopes.resolve(conn, playlist, _scope_account(playlist, account_id)) if playlist is not None else None
    if scope is None and not video:
        return None
    args = {'account': account_id, 'scope': scope, 'video': video, 'before': before, 'through': through}
    scope_filter = 'AND playback_scope_id=:scope' if scope is not None else ''
    video_filter = 'AND playback_video_id=:video' if video is not None else ''
    verified = conn.execute(f'''SELECT playback_account_id AS account_id,s.provider_playlist_id AS playlist,
            y.video_id AS video,f.owner_id AS response_id,playback_at AS at
        FROM collection_file_writes f JOIN playlist_scopes s ON s.id=f.playback_scope_id
        JOIN track_sources y ON y.video_id=f.playback_video_id
        WHERE f.kind='listening-evidence' AND f.selected=1 AND playback_account_id=:account
          AND playback_at BETWEEN :before AND :through
          {scope_filter} {video_filter}
        ORDER BY at DESC,y.video_id DESC,s.id,f.id DESC LIMIT 1''', args).fetchone()
    rows = pending(conn)
    if not rows:
        return dict(verified) if verified else None
    if not conn.execute('SELECT 1 FROM accounts WHERE id=?', (account_id,)).fetchone():
        return dict(verified) if verified else None
    matching = [
        row for row in rows
        if row.get('account_id') == account_id
        and (scope is None or row.get('playlist_scope_id') == scope)
        and (video is None or row.get('video_id') == video)
        and before <= row.get('bound_at', float('-inf')) <= through
    ]
    if not matching:
        return dict(verified) if verified else None
    scope_ids = list({row['playlist_scope_id'] for row in matching})
    video_ids = list({row['video_id'] for row in matching})
    scopes = {
        row['id']: row
        for row in conn.execute(
            f'SELECT id,provider_playlist_id,kind,account_id FROM playlist_scopes WHERE id IN ({in_placeholders(scope_ids)})',
            scope_ids,
        )
        if row['kind'] in ('app', 'shared') or row['account_id'] == account_id
    }
    videos = {
        row[0] for row in conn.execute(
            f'SELECT video_id FROM track_sources WHERE video_id IN ({in_placeholders(video_ids)})',
            video_ids,
        )
    }
    candidates = [
        (row['bound_at'], row['video_id'], row['playlist_scope_id'], {
            'account_id': account_id,
            'playlist': scopes[row['playlist_scope_id']]['provider_playlist_id'],
            'video': row['video_id'],
            'opportunity_id': row['opportunity_id'],
            'option_id': row['option_id'],
            'at': row['bound_at'],
        })
        for row in matching
        if row['playlist_scope_id'] in scopes and row['video_id'] in videos
    ]
    if not candidates:
        return dict(verified) if verified else None
    candidates.sort(key=lambda item: item[2])
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    best = candidates[0][3]
    if verified is None or best['at'] > verified['at']:
        return best
    return dict(verified)
