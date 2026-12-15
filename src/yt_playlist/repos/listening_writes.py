"""Reconcile listening evidence inside the caller's database transaction."""
import datetime as dt
import logging
import os
from pathlib import Path

from yt_playlist.repos import catalog_keys as catalog
from yt_playlist.repos import recording_library, recommendation_invalidation
from yt_playlist.core.listening_calendar import zone as _zone, day_at
from yt_playlist.repos.listening_calendar_storage import reconcile_foreign_days

logger = logging.getLogger(__name__)


def machine_timezone():
    name = os.environ.get('TZ','').lstrip(':')
    if _zone(name):
        return name
    try:
        name = str(Path('/etc/localtime').resolve()).split('/zoneinfo/',1)[1]
    except (OSError,IndexError):
        name = 'UTC'
    return name if _zone(name) else 'UTC'


def calendar(conn,account_id,source_timezone=None):
    """First explicit IANA calendar wins; imports before it are safely reprojected.

    A different later source calendar is retained on coarse evidence. A date in
    that calendar cannot be converted to an account date without a timestamp.
    """
    explicit = _zone(source_timezone)
    if source_timezone and explicit is None:
        logger.warning('Ignoring invalid listening timezone %r',source_timezone)
    row = conn.execute('SELECT listening_timezone, listening_timezone_confirmed FROM accounts WHERE id=?',
                       (account_id,)).fetchone()
    if row is None:
        raise ValueError('Listening calendar requires a recorded account')
    name, confirmed = row
    if name is None:
        name = source_timezone if explicit else machine_timezone()
        conn.execute('UPDATE accounts SET listening_timezone=?,listening_timezone_confirmed=? WHERE id=?',
                     (name,int(explicit is not None),account_id))
    elif not confirmed and explicit is not None:
        subjects = recording_library.listening_subjects(conn, account=account_id)
        name = source_timezone
        conn.execute('UPDATE accounts SET listening_timezone=?,listening_timezone_confirmed=1 WHERE id=?',
                     (name,account_id))
        for event in conn.execute('SELECT id,played_at FROM play_events WHERE account_id=?',
                                  (account_id,)).fetchall():
            store_event_day(conn, event['id'], day_at(event['played_at'], name), None)
        conn.execute('UPDATE listening_observations SET day=CASE WHEN timezone=? THEN source_day END '
                     "WHERE account_id=? AND precision='calendar_day'",
                     (name,account_id))
        reconcile_foreign_days(conn,account_id, notify=False)
        recording_library.refresh_listening(conn, subjects)
        if subjects:
            recommendation_invalidation.queue_refresh(conn)
    return name


def project_event(conn,event_id,account_id,timestamp,*,timezone=None,source=None):
    name = timezone or calendar(conn,account_id)
    store_event_day(conn, event_id, day_at(timestamp,name), source)
    subjects = conn.execute('SELECT recording_id,unresolved_subject_key FROM play_events WHERE id=?',
                            (event_id,)).fetchall()
    recording_library.refresh_listening(conn, subjects)
    if subjects:
        recommendation_invalidation.queue_refresh(conn)


def store_event_day(conn, event_id, day, source):
    conn.execute('UPDATE play_events SET day=? WHERE id=?', (day, event_id))
    add_source(conn, event_id, source)


def add_source(conn, event_id, source):
    if source is not None:
        if not isinstance(source, str):
            raise ValueError('Play source must be text')
        conn.execute('INSERT INTO play_event_sources(event_id,source) VALUES (?,?) '
                     'ON CONFLICT(event_id,source) DO NOTHING', (event_id, source))


def membership_reference(conn,account_id,playlist_ytm_id):
    if not playlist_ytm_id:
        return None
    memberships = conn.execute('SELECT p.id,p.is_current FROM playlists p '
        'JOIN playlist_scopes s ON s.id=p.playlist_scope_id WHERE p.account_id=? '
        'AND s.provider_playlist_id IN (?,?) ORDER BY p.is_current DESC LIMIT 2',
        (account_id,playlist_ytm_id,playlist_ytm_id.removeprefix('RDAMPL'))).fetchall()
    if len(memberships) == 1 or (len(memberships) == 2 and memberships[0][1] > memberships[1][1]):
        return memberships[0][0]
    return None


def require_event_membership(conn, account_id, playlist_ytm_id, membership_ref_id, *, local_capture_id=None):
    from yt_playlist.core import sqlite as sqlite3
    if membership_ref_id is None or local_capture_id is not None:
        return
    if not conn.execute(
        'SELECT 1 FROM playlists m JOIN playlist_scopes s ON s.id=m.playlist_scope_id '
        "WHERE m.id=? AND m.account_id=? AND (?=s.provider_playlist_id OR ?='RDAMPL'||s.provider_playlist_id)",
        (membership_ref_id, account_id, playlist_ytm_id, playlist_ytm_id),
    ).fetchone():
        raise sqlite3.IntegrityError('Listening membership disagrees with captured account or playlist')


def append_event(conn,account_id,key,timestamp,*,video_id=None,playlist_ytm_id=None,
                 like_status=None,is_generated=None):
    """Capture raw provenance once; resolve only the demonstrated exact subject."""
    subject = catalog.play_key(conn,key,video_id)
    row = conn.execute('SELECT id FROM recordings WHERE identity_key=?',(subject,)).fetchone()
    membership_ref = membership_reference(conn,account_id,playlist_ytm_id)
    require_event_membership(conn, account_id, playlist_ytm_id, membership_ref)
    event = conn.execute('INSERT INTO play_events(account_id,raw_identity_key,recording_id,unresolved_subject_key,'
        'video_id,played_at,playlist_ytm_id,like_status,is_generated,membership_ref_id) VALUES (?,?,?,?,?,?,?,?,?,?)',
        (account_id,key,row[0] if row else None,None if row else subject,video_id,timestamp,
         playlist_ytm_id,like_status,is_generated,membership_ref)).lastrowid
    recommendation_invalidation.queue_refresh(conn)
    return event


def resolve_pending(conn,recording_id, *, notify=True):
    """Late catalog admission can resolve text evidence, but never an unknown exact YouTube source."""
    keys = {r[0] for r in conn.execute('SELECT alias FROM recording_aliases WHERE recording_id=? '
        'UNION SELECT identity_key FROM recordings WHERE id=?',(recording_id,recording_id))}
    changed = False
    previous = []
    for key in keys:
        resolved = catalog.resolve_key(conn,key)
        target = conn.execute('SELECT id FROM recordings WHERE identity_key=?',(resolved,)).fetchone()
        if not target or target[0]!=recording_id:
            continue
        for table in ('play_events','listening_observations'):
            exact = " AND NULLIF(trim(video_id),'') IS NULL" if table=='play_events' else ''
            previous.extend(conn.execute(f'SELECT recording_id,unresolved_subject_key FROM {table} '
                f'WHERE recording_id IS NULL AND raw_identity_key=?{exact}', (key,)).fetchall())
            result = conn.execute(f'UPDATE main.{table} SET recording_id=?,unresolved_subject_key=NULL '
                f'WHERE recording_id IS NULL AND raw_identity_key=?{exact}',(recording_id,key))
            changed = changed or result.rowcount>0
    if changed:
        from yt_playlist.repos.listening_calendar_storage import reconcile_recordings
        reconcile_recordings(conn,{recording_id}, notify=False)
        recording_library.refresh_listening(conn, [*previous, (recording_id, None)], keys=keys)
        if notify:
            recommendation_invalidation.queue_refresh(conn)
    return changed


def observe_day(conn,account_id,key,source_day,source,timezone,observed_at,*,reconcile=True):
    """Retain a coarse source contribution; daily projection deduplicates subjects."""
    dt.date.fromisoformat(source_day)
    name = calendar(conn,account_id)
    subject = catalog.resolve_key(conn,key) or key
    recording = conn.execute('SELECT id FROM recordings WHERE identity_key=?',(subject,)).fetchone()
    day = source_day if timezone==name else None
    conn.execute(
        'INSERT INTO main.listening_observations(account_id,raw_identity_key,unresolved_subject_key,recording_id,'
        'source_day,day,source,timezone,precision,first_observed_at,last_observed_at) '
        "VALUES (?,?,?,?,?,?,?,?,'calendar_day',?,?) "
        'ON CONFLICT(account_id,raw_identity_key,source_day,source,timezone) DO UPDATE SET '
        'first_observed_at=MIN(first_observed_at,excluded.first_observed_at),'
        'last_observed_at=MAX(last_observed_at,excluded.last_observed_at)',
        (account_id,key,None if recording else subject,recording[0] if recording else None,source_day,day,source,
         timezone,observed_at,observed_at))
    recording_library.refresh(conn, (recording[0],) if recording else (), keys=(subject,), saved=False, collection=False)
    scope = None
    if day is None:
        scope = subject, source_day, timezone
        if reconcile:
            reconcile_foreign_days(conn,account_id,observations={scope}, notify=False)
    recommendation_invalidation.queue_refresh(conn)
    return scope


def day_count(conn,account_id):
    return conn.execute('SELECT COUNT(*) FROM listening_days WHERE account_id=?',(account_id,)).fetchone()[0]


def delete_source(conn,source,account_id=None, *, notify=True):
    from yt_playlist.core.history_policy import removable_source
    removable_source(source)
    scope = '' if account_id is None else ' AND account_id=?'
    args = (source,) if account_id is None else (source,account_id)
    subjects = conn.execute('SELECT recording_id,unresolved_subject_key FROM listening_observations WHERE source=?' + scope +
        ' UNION SELECT recording_id,unresolved_subject_key FROM play_events WHERE EXISTS '
        '(SELECT 1 FROM play_event_sources s WHERE s.event_id=play_events.id AND s.source=?)' + scope, args * 2).fetchall()
    conn.execute('DELETE FROM listening_observations WHERE source=?'+scope,args)
    conn.execute('DELETE FROM play_events WHERE EXISTS '
                 '(SELECT 1 FROM play_event_sources s WHERE s.event_id=play_events.id AND s.source=?) '
                 'AND NOT EXISTS (SELECT 1 FROM play_event_sources other '
                 'WHERE other.event_id=play_events.id AND other.source<>?)' + scope,
                 (source, *args))
    conn.execute('DELETE FROM play_event_sources WHERE source=? AND event_id IN '
                 '(SELECT id FROM play_events WHERE 1=1' + scope + ')', args)
    recording_library.refresh_listening(conn, subjects)
    if source == 'spotify_export':
        _cleanup_orphan_unresolved_spotify(conn, subjects)
    if subjects and notify:
        recommendation_invalidation.queue_refresh(conn)
    return bool(subjects)


def _cleanup_orphan_unresolved_spotify(conn, subjects):
    from yt_playlist.core import sqlite as sqlite3
    from yt_playlist.repos import track_sources
    for rid, _ in subjects:
        if rid is None:
            continue
        sources = conn.execute(
            'SELECT id, source_type, source_ref FROM track_sources WHERE recording_id=?', (rid,)
        ).fetchall()
        if (len(sources) != 1 or sources[0][1] != 'unresolved'
                or not (sources[0][2] or '').startswith('spotify:track:')):
            continue
        if conn.execute('SELECT 1 FROM recordings WHERE id=? AND discovery_entry_id IS NOT NULL', (rid,)).fetchone():
            continue
        if any(conn.execute(sql, (rid,)).fetchone() for sql in (
            'SELECT 1 FROM play_events WHERE recording_id=? LIMIT 1',
            'SELECT 1 FROM listening_observations WHERE recording_id=? LIMIT 1',
            'SELECT 1 FROM discovery_sources WHERE recording_id=? LIMIT 1',
        )):
            continue
        eid = sources[0][0]
        if any(conn.execute(sql, (eid,)).fetchone() for sql in (
            'SELECT 1 FROM playlist_items WHERE track_source_id=? LIMIT 1',
            'SELECT 1 FROM album_occurrence_sources WHERE entry_id=? LIMIT 1',
            'SELECT 1 FROM album_item_observations WHERE entry_id=? LIMIT 1',
        )):
            continue
        try:
            track_sources.delete(conn, eid)
            catalog.delete_recording(conn, rid)
        except sqlite3.IntegrityError:
            pass


def remove_source(conn,source,account_id=None):
    """Remove only known contributions, preserving overlapping and unknown evidence."""
    changed = delete_source(conn,source,account_id, notify=False)
    for row in conn.execute('SELECT id FROM accounts WHERE listening_timezone IS NOT NULL' +
                            ('' if account_id is None else ' AND id=?'),
                            () if account_id is None else (account_id,)).fetchall():
        changed |= reconcile_foreign_days(conn,row[0], notify=False)
    if changed:
        recommendation_invalidation.queue_refresh(conn)
