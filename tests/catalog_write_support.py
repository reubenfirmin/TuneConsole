"""Catalog identity operations. Callers own transactions and the Store lock.

The integer entry handle preserves old URLs/actions. It resolves to a recording and,
when known, an exact YouTube item. Text keys are opaque compatibility labels, never
evidence that two YouTube sources contain the same recording.
"""
import json
import time

from yt_playlist.util.matching import identity_key, normalize
from yt_playlist.core.catalog_identity import ITEM_FIELDS, RECORDING_FIELDS, unresolved_ref
from yt_playlist.repos.catalog_keys import redirect, resolve_key, play_key
from yt_playlist.core.catalog_state import rekey_state as rekey_serialized_state
from yt_playlist.repos import (
    metadata_writes as metadata,
    metadata_runtime,
)
from yt_playlist.repos import (
    association_work,
    artist_catalog as artists,
    album_catalog as albums,
)
from yt_playlist.repos import mood
from yt_playlist.repos import track_sources
from yt_playlist.repos import recommendation_impressions
from yt_playlist.repos import feedback_writes
from yt_playlist.repos import provider_query_state as provider_queries
from yt_playlist.core.track_policy import artwork_update




def choose_field(conn, entry_id, field, value, source='user', *, now=None):
    if field not in (*ITEM_FIELDS,*RECORDING_FIELDS):
        raise ValueError(f'Unknown metadata field: {field}')
    previous = provider_queries.identity(conn, entry_id, field)
    observation = metadata.record_choice(conn,entry_id,field,value,source,now=now)
    if field == 'artist' and value:
        credits = conn.execute('SELECT artist_id FROM entry_artists WHERE entry_id=?', (entry_id,)).fetchall()
        if len(credits) == 1:
            conn.execute("INSERT OR IGNORE INTO artist_aliases VALUES (?,?,'user_correction')",
                         (credits[0][0],value))
        elif not credits:
            artists.observe(conn,entry_id,value,source='user_correction',now=now)
    provider_queries.resume_changed(conn, entry_id, field, previous)
    return observation


def withdraw_choice(conn, entry_id, field, *, now=None):
    previous = provider_queries.identity(conn, entry_id, field)
    result = _withdraw_choice(conn, entry_id, field, now=now)
    provider_queries.resume_changed(conn, entry_id, field, previous)
    return result


def _withdraw_choice(conn, entry_id, field, *, now=None):
    if field not in (*ITEM_FIELDS, *RECORDING_FIELDS):
        raise ValueError(f'Unknown metadata field: {field}')
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    return metadata_runtime.choose(conn, entry_id, field, withdraw=True, now=now)


def update_artwork(conn, entry_id, url, *, source, observation_id=None):
    """Explicit choices win; real YouTube art refreshes, and provider art only fills missing covers.

    Missing/placeholder observations never displace useful artwork, including provider recovery.
    This applies to both discovery and library ingestion because artwork belongs to the item.
    """
    if not isinstance(url, str) or not url.strip():
        return
    if metadata.has_choice(conn, entry_id, 'thumbnail'):
        return
    row = conn.execute('SELECT thumbnail FROM catalog_tracks WHERE id=?', (entry_id,)).fetchone()
    if row is None:
        return
    selected = artwork_update(row['thumbnail'], url, source=source)
    if selected is not None:
        metadata.select(conn,entry_id,'thumbnail',selected,source,observation_id=observation_id)


def replace_hints(conn, entry_id, fields):
    """Direct findings can replace retained import hints once; selected values stay protected."""
    for field, value in fields.items():
        if field in (*RECORDING_FIELDS, *ITEM_FIELDS) and value is not None:
            source = metadata.selected_source(conn, entry_id, field)
            if source in ('catalog_import', 'discovery_import'):
                metadata.select(conn, entry_id, field, value, 'catalog_hint_replacement')


def invalidate_derived(conn):
    from yt_playlist.repos.recommendation_invalidation import catalog_changed

    catalog_changed(conn)


def rekey_state(conn, old_key, new_key, recording_id, *, previous_recording_id=None,
                reconcile_calendar=True, rekey_impressions=recommendation_impressions.rekey):
    """Move only established associations; raw observations and unknown aliases stay intact."""
    subject = previous_recording_id or recording_id
    from yt_playlist.repos import album_tracklists
    album_tracklists.reassociate(conn,subject,recording_id)
    conn.execute('UPDATE rec_served_impressions SET identity_key=?,recording_id=? WHERE recording_id=?',
                 (new_key, recording_id, subject))
    for table in ('play_events','listening_observations'):
        conn.execute(f'UPDATE main.{table} SET recording_id=?,unresolved_subject_key=NULL WHERE recording_id=?',
                     (recording_id,subject))
    if reconcile_calendar:
        from yt_playlist.repos.listening_calendar_storage import reconcile_recordings
        reconcile_recordings(conn, {subject, recording_id}, notify=False)
    for row in conn.execute('SELECT rowid,* FROM rec_feedback WHERE recording_id=?', (subject,)).fetchall():
        feedback_writes.delete(conn, 'rowid=?', (row['rowid'],))
        if previous_recording_id is not None and row['kind'] in ('like', 'dislike', 'like_grad'):
            # Association rating feedback and guards have one owner: the projector
            # below reconciles the retained contributions using the pre-merge rows.
            continue
        feedback_writes.write(conn, dict(surface=row['surface'], item_key=new_key, kind=row['kind'],
            reason=row['reason'], scope=row['scope'], until=row['until'], created_at=row['created_at'],
            target_type=row['target_type'], recording_id=recording_id), age='newer')
    rekey_impressions(conn, old_key, new_key)
    mood.reassociate(conn, old_key, recording_id, previous_recording_id=previous_recording_id)
    from yt_playlist.repos import recording_library
    recording_library.refresh(conn, (subject, recording_id), keys=(old_key, new_key))
    from yt_playlist.repos import recommendation_invalidation
    recommendation_invalidation.queue_refresh(conn)
    from yt_playlist.repos import road_trip_draft_documents
    road_trip_draft_documents.rekey(conn, {old_key: new_key})
    from yt_playlist.repos import playlist_recipe_state
    for scope, created_at in playlist_recipe_state.created_ats(conn, 'recipe').items():
        value = playlist_recipe_state.load(conn,scope)
        try:
            revised = rekey_serialized_state(value,{old_key:new_key})
        except ValueError:
            continue
        if revised != value:
            playlist_recipe_state.save(conn,scope,revised,created_at)
    for scope, created_at in playlist_recipe_state.created_ats(conn, 'canvas').items():
        raw = playlist_recipe_state.load_canvas(conn,scope)
        try:
            value = json.loads(raw)
            revised = rekey_serialized_state(value,{old_key:new_key})
        except (ValueError,TypeError):
            continue
        if revised != value:
            playlist_recipe_state.save_canvas(conn,scope,json.dumps(revised),created_at)


def add_alias(conn, alias, recording_id, source):
    conn.execute('INSERT OR IGNORE INTO recording_aliases VALUES (?,?,?)', (alias,recording_id,source))
    rows = conn.execute('SELECT r.id,r.identity_key,r.artist FROM recording_aliases a JOIN recordings r ON r.id=a.recording_id WHERE a.alias=?', (alias,)).fetchall()
    if len(rows) < 2:
        mood.resolve_pending(conn, alias)
        return
    # Once an alias becomes ambiguous, nobody keeps the bare key as a privileged first match.
    renamed = False
    for row in rows:
        if row['identity_key'] != alias:
            continue
        key = f"@recording:{row['id']}|" + normalize(row['artist'] or '')
        conn.execute('UPDATE recordings SET identity_key=? WHERE id=?', (key,row['id']))
        from yt_playlist.repos import content_work
        content_work.enqueue(conn, (row['identity_key'], key))
        rekey_state(conn,alias,key,row['id'])
        renamed = True
    mood.resolve_pending(conn, alias)
    # Existing embeddings/proposals use the previous key space. Rebuild, retaining rollback artifacts.
    if renamed:
        invalidate_derived(conn)


def upsert(conn, video_id, title, artist, album=None, duration_s=None, available=None,
           video_type=None, artist_browse_id=None, album_browse_id=None, thumbnail=None,
           created_at=None, *, library=False, source_ref=None, preferred_key=None, credits=None):
    from yt_playlist.repos import recording_library
    if available is not None and (type(available) not in (bool,int) or available not in (0,1)):
        raise ValueError('Availability must be a boolean or integer 0/1')
    video_id = video_id if video_id and video_id.strip() else None
    source_ref = None if video_id else (source_ref or unresolved_ref(album_browse_id or album,title,artist))
    column = 'video_id' if video_id else 'source_ref'
    row = conn.execute('SELECT id,recording_id FROM track_sources WHERE ' + column + '=?', (video_id or source_ref,)).fetchone()
    from yt_playlist.repos import recommendation_invalidation
    before = _refresh_inputs(conn, row['id']) if row else None
    now = time.time() if created_at is None else created_at
    previous = []
    if row is None:
        alias = preferred_key or identity_key(title,artist)
        rid = conn.execute('INSERT INTO recordings(identity_key,title,artist,created_at) VALUES (?,?,?,?)', ('@new:'+str(time.time_ns()),title,artist,now)).lastrowid
        existing = conn.execute('SELECT 1 FROM recording_aliases WHERE alias=? LIMIT 1', (alias,)).fetchone()
        key = f'@recording:{rid}|' + normalize(artist or '') if existing else alias
        conn.execute('UPDATE recordings SET identity_key=? WHERE id=?', (key,rid))
        from yt_playlist.repos import content_work
        content_work.enqueue(conn, (key,))
        entry_id = track_sources.create(conn, rid, video_id, source_ref, title, artist, notify=False)
        add_alias(conn,alias,rid,'youtube' if video_id else 'source_entry')
        add_alias(conn,identity_key(title,artist),rid,'youtube' if video_id else 'source_entry')
        previous = conn.execute('SELECT recording_id,unresolved_subject_key FROM play_events '
            'WHERE recording_id IS NULL AND (video_id=? OR unresolved_subject_key=?)', (video_id, key)).fetchall()
        if video_id:
            association_work.admit(conn, video_id, rid, now)
            conn.execute('UPDATE main.play_events SET recording_id=?,unresolved_subject_key=NULL '
                         'WHERE video_id=? AND recording_id IS NULL', (rid,video_id))
        # An unresolved exact-video observation must never borrow this new recording's text key.
        current_key = conn.execute('SELECT identity_key FROM recordings WHERE id=?', (rid,)).fetchone()[0]
        conn.execute("UPDATE main.play_events SET unresolved_subject_key='@unresolved-video:'||video_id "
                     "WHERE recording_id IS NULL AND unresolved_subject_key=? AND NULLIF(trim(video_id),'') IS NOT NULL "
                     "AND NOT EXISTS(SELECT 1 FROM track_sources y WHERE y.video_id=play_events.video_id)", (current_key,))
    else:
        entry_id, rid = row['id'], row['recording_id']
        add_alias(conn,identity_key(title,artist),rid,'youtube' if video_id else 'source_entry')
    # Metadata refresh never overwrites an effective title/credit correction or its reset value.
    values = dict(album=album,duration_s=duration_s,available=None if available is None else int(available),
                  video_type=video_type,artist_browse_id=artist_browse_id,album_browse_id=album_browse_id)
    for field,value in values.items():
        if value is not None:
            selected = metadata.selected_source(conn,entry_id,field)
            if selected in (None,'youtube','legacy_unknown'):
                metadata.select(conn,entry_id,field,value,'youtube',now=now,notify=False)
    for field,value in (('title',title),('artist',artist),('orig_title',title),('orig_artist',artist)):
        if metadata.selected_source(conn,entry_id,field) is None:
            metadata.select(conn,entry_id,field,value,'youtube',now=now,notify=False)
    artists.observe(conn,entry_id,artist,credits,browse_id=artist_browse_id,now=now)
    update_artwork(conn, entry_id, thumbnail, source='youtube')
    if library:
        track_sources.save_to_library(conn, (entry_id,), now)
    if album_browse_id or album:
        albums.link(conn,entry_id,album_browse_id,title=album,artist=artist)
    from yt_playlist.repos import listening_writes as listening
    resolved = listening.resolve_pending(conn,rid, notify=False)
    recording_library.refresh(conn, recording_library.affected(conn, entries=(entry_id,)) |
        {row[0] for row in previous}, keys={row[1] for row in previous if row[1] is not None})
    if previous or resolved or before != _refresh_inputs(conn, entry_id):
        recommendation_invalidation.queue_refresh(conn)
    return entry_id


def _refresh_inputs(conn, entry):
    from yt_playlist.repos import recommendation_invalidation
    fields = ','.join('s.'+field for field in sorted(recommendation_invalidation.SOURCE_INPUTS)) + ',' + ','.join(
        'r.'+field for field in sorted(recommendation_invalidation.RECORDING_INPUTS))
    row = conn.execute(f'SELECT {fields} FROM track_sources s JOIN recordings r ON r.id=s.recording_id WHERE s.id=?',
                       (entry,)).fetchone()
    return tuple(row) if row else None
