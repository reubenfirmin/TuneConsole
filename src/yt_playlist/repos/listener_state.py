"""Persistence for the dated listener replay, its last publication and choice input."""
import json

from yt_playlist.core.rec_model_policy import CHOICE_SUPPORT_SURFACE, PERMANENT_SURFACE, PERMANENT_WORK
from yt_playlist.core.sql import fetch_in_chunks
from yt_playlist.repos import rating_actions, recording_library
from yt_playlist.repos.album_queries import PRIMARY_IDS
from yt_playlist.repos.state_document_files import LISTENER


SURFACES = (PERMANENT_SURFACE, PERMANENT_WORK, CHOICE_SUPPORT_SURFACE)
FILES = dict(zip(SURFACES, LISTENER.names, strict=True))


def discovery_views(conn, through):
    """Discovery records device views. Its play markers only control rotation."""
    return conn.execute(f'''
        WITH shown AS (
            SELECT kind,subject_id,count(*) n,max(shown_at) latest FROM discovery_impressions
            WHERE shown_at<=? AND substr(view_id,1,5)<>'play:' GROUP BY kind,subject_id
        )
        SELECT 'recording',r.identity_key,s.n,s.latest FROM shown s
        JOIN ({recording_library.ENRICHMENT_SQL}) r ON s.kind='track' AND r.recording_id=s.subject_id
        UNION ALL
        SELECT 'artist',a.name,s.n,s.latest FROM shown s JOIN artists a ON s.kind='artist' AND a.id=s.subject_id
        UNION ALL
        SELECT 'release',p.provider_id,s.n,s.latest FROM shown s JOIN {PRIMARY_IDS} p
          ON s.kind='album' AND p.album_id=s.subject_id AND p.provider='youtube'
    ''', (through,)).fetchall()


def visible_artists(conn, keys):
    """Apply the shared Library plus Discovery scope before crediting visible recordings."""
    return dict(fetch_in_chunks(conn, f'''
        SELECT r.identity_key,min(nullif(t.artist,'')) FROM ({recording_library.ENRICHMENT_SQL}) r
        LEFT JOIN catalog_tracks t ON t.recording_id=r.recording_id
        WHERE r.identity_key IN ({{}}) GROUP BY r.identity_key
    ''', list(keys)))


def direct_preferences(conn, through):
    """Active marks and saves only. Membership of a song playlist supplies no rating."""
    # Multiple uploads can represent one recording. Keep the latest device
    # observation and respect a lifted exclusion on the canonical key.
    marks = conn.execute(f'''
        WITH as_of AS (
            SELECT account_id,video_id,recording_id,source,status,observed_at,rowid AS seq
            FROM item_ratings WHERE observed_at<=?
            UNION ALL
            -- A later change overwrites the current row. Recover the last
            -- confirmed action only for those superseded observations.
            SELECT a.account_id,a.video_id,NULL,a.source,a.status,a.at,a.id
            FROM item_ratings i JOIN {rating_actions.VIEW} a
              ON a.account_id=i.account_id AND a.video_id=i.video_id
            WHERE i.observed_at>? AND a.at<=?
        ), observations AS (
            SELECT i.account_id, i.source, i.status, i.observed_at, r.identity_key,
                   row_number() OVER (
                       PARTITION BY r.recording_id, i.account_id, i.video_id
                       ORDER BY i.observed_at DESC, i.seq DESC) AS position
            FROM as_of i
            LEFT JOIN track_sources t ON t.video_id=i.video_id
            JOIN recordings origin ON origin.id=coalesce(i.recording_id,t.recording_id)
            JOIN ({recording_library.ENRICHMENT_SQL}) r
              ON r.recording_id=coalesce(origin.redirect_recording_id,origin.id)
        )
        SELECT o.account_id,o.identity_key,o.status,o.source,o.observed_at
        FROM observations o LEFT JOIN rec_feedback f ON f.item_key=o.identity_key
            AND f.surface='rating_override' AND f.kind='unban' AND f.scope='' AND f.created_at<=?
        WHERE o.position=1 AND o.status IN ('LIKE','DISLIKE')
          AND (o.status<>'DISLIKE' OR f.created_at IS NULL
               OR (o.source IN ('api','action') AND o.observed_at>f.created_at))
        ORDER BY o.account_id,o.identity_key,o.status='DISLIKE',o.observed_at
    ''', (through, through, through, through))
    result = {}
    for account, key, status, source, at in marks:
        result[f'{account}:recording:{key}'] = dict(status=status, source=source, observed_at=at)
    for account, browse, at in conn.execute(f'''
            SELECT m.account_id,p.provider_id,m.saved_at FROM saved_album_memberships m
            JOIN {PRIMARY_IDS} p ON p.album_id=m.album_id AND p.provider IN ('youtube','local')
            WHERE m.saved_at IS NULL OR m.saved_at<=?''', (through,)):
        result[f'{account}:release:{browse}'] = dict(status='SAVED', source='collection', observed_at=at)
    for account, browse, response, at in conn.execute(f'''
            SELECT f.account_id,p.provider_id,f.response,f.created_at FROM album_feedback f
            JOIN {PRIMARY_IDS} p ON p.album_id=f.album_id AND p.provider='youtube'
            WHERE f.created_at<=? AND (f.withdrawn_at IS NULL OR f.withdrawn_at>?)
            ORDER BY f.created_at,f.source_browse_id,f.id''', (through, through)):
        # Known says nothing about preference. A judgment can be cleared
        # independently of the saved membership and the dated returns.
        if response in ('more', 'reject'):
            subject = f'{account}:release:{browse}'
            result[subject] = dict(status=response.upper(), source='album_feedback', observed_at=at,
                                   saved=subject in result)
    return result


def encoded(conn, surface):
    value = LISTENER.read(conn, FILES[surface])
    return json.dumps(value['payload'], allow_nan=False) if value is not None else None


def present(conn, surface):
    return LISTENER.reference(conn, FILES[surface]) is not None


def write(conn, surface, raw, now):
    value = json.loads(raw)
    if surface not in SURFACES or not isinstance(value, dict):
        raise ValueError('Invalid listener model document')
    LISTENER.write(conn, FILES[surface], {'payload': value, 'updated_at': now})
