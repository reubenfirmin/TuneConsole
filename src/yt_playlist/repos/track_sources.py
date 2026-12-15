"""Exact YouTube sources and unresolved imports share one stable source ID space."""
from yt_playlist.core import metadata_values
from yt_playlist.core.sql import in_placeholders
from yt_playlist.repos import (
    content_work,
    recommendation_invalidation,
    recording_library,
    recording_metadata,
    recording_selection,
    source_metadata,
    vibe_model_queries,
)


FIELDS = metadata_values.ITEM_FIELDS
SOURCE_COLUMNS = metadata_values.SOURCE_COLUMNS


def save_to_library(conn, entries, added_at, *, origin='observed'):
    entries = tuple(entries)
    conn.executemany('UPDATE track_sources SET library_origin=?,library_added_at=? '
                     'WHERE id=? AND library_origin IS NULL',
                     ((origin, added_at, entry) for entry in entries))
    refresh_projection(conn, recording_library.affected(conn, entries=entries, include_albums=False))
    recording_library.refresh(conn, recording_library.affected(conn, entries=entries, include_albums=False),
                              listened=False, collection=False)


def remove_from_library(conn, video_id):
    entries = [row[0] for row in conn.execute('SELECT id FROM track_sources WHERE video_id=?', (video_id,))]
    conn.execute('UPDATE track_sources SET library_origin=NULL,library_added_at=NULL '
                 'WHERE video_id=? AND library_origin IS NOT NULL', (video_id,))
    refresh_projection(conn, recording_library.affected(conn, entries=entries, include_albums=False))
    recording_library.refresh(conn, recording_library.affected(conn, entries=entries, include_albums=False),
                              listened=False, collection=False)


def create(conn, recording, video, ref, title, artist, *, retain_original=True, local=None, notify=True):
    original = (title, artist) if retain_original else (None, None)
    kind = 'local' if local else 'youtube' if video else 'unresolved'
    columns = ['recording_id', 'video_id', 'source_ref', 'title', 'artist', 'orig_title', 'orig_artist', 'source_type']
    values = [recording, video, ref, title, artist, *original, kind]
    if local:
        for column in ('local_id', 'local_root', 'local_path', 'local_present'):
            columns.append(column)
            values.append(local[column])
    entry = conn.execute('INSERT INTO track_sources(' + ','.join(columns) + ') VALUES (' +
                         in_placeholders(values) + ')', values).lastrowid
    if local:
        from yt_playlist.repos import local_document_state
        local_document_state.write_file(conn, local['local_id'], local['local_file'])
    source_metadata.refresh_entries(conn, (entry,))
    if notify:
        recommendation_invalidation.recordings_changed(conn, (recording,))
    return entry


def reassign_sample_recording(conn, recording_id, *, sample_id=None, video_id=None):
    from yt_playlist.core import sqlite as sqlite3
    if sample_id is not None:
        if conn.execute(
            'SELECT 1 FROM sample_attributes s WHERE s.id=? AND s.recording_id<>? '
            'AND EXISTS (SELECT 1 FROM measurement_samples m WHERE m.sample_id=s.id)',
            (sample_id, recording_id),
        ).fetchone():
            raise sqlite3.IntegrityError('Retire measurement sample links before reassociation')
        return conn.execute(
            'UPDATE sample_attributes SET recording_id=? WHERE id=? AND recording_id<>?',
            (recording_id, sample_id, recording_id),
        ).rowcount
    if video_id is not None:
        if conn.execute(
            'SELECT 1 FROM sample_attributes s WHERE s.video_id=? AND s.recording_id<>? '
            'AND EXISTS (SELECT 1 FROM measurement_samples m WHERE m.sample_id=s.id)',
            (video_id, recording_id),
        ).fetchone():
            raise sqlite3.IntegrityError('Retire measurement sample links before reassociation')
        return conn.execute(
            'UPDATE sample_attributes SET recording_id=? WHERE video_id=? AND recording_id<>?',
            (recording_id, video_id, recording_id),
        ).rowcount
    return 0


def reassign(conn, video, recording):
    from yt_playlist.core import sqlite as sqlite3
    previous = conn.execute('SELECT id,recording_id FROM track_sources WHERE video_id=?', (video,)).fetchone()
    if previous is None or previous[1] == recording:
        return False
    if conn.execute(
        'SELECT 1 FROM track_sources s JOIN recordings r ON r.discovery_entry_id=s.id '
        'WHERE s.video_id=? AND r.id<>?',
        (video, recording),
    ).fetchone():
        raise sqlite3.IntegrityError('Replace discovery representative before reassociation')
    owners = (previous[1], recording)
    before = vibe_model_queries.recording_artists(conn, owners)
    channels = {rid: [row[0] for row in conn.execute(
        "SELECT vibe FROM recording_vibes WHERE recording_id=? AND source='audio_measurement'", (rid,))]
        for rid in owners}
    changed = conn.execute('UPDATE track_sources SET recording_id=?,playback_preferred=0 WHERE video_id=? AND recording_id<>?',
                           (recording, video, recording)).rowcount > 0
    if changed:
        from yt_playlist.repos import album_tracklists
        recording_metadata.refresh_recordings(conn, owners)
        recording_metadata.refresh_credits(conn, owners)
        conn.execute('DELETE FROM recording_vibes WHERE recording_id=?', (previous[1],))
        conn.execute('DELETE FROM measurement_samples WHERE sample_id IN '
                     '(SELECT id FROM sample_attributes WHERE video_id=?)', (video,))
        reassign_sample_recording(conn, recording, video_id=video)
        after = vibe_model_queries.recording_artists(conn, owners)
        for rid in owners:
            vibe_model_queries.artist_refreshes(conn, set(before[rid]) | set(after[rid]), channels[rid])
            content_work.for_recording(conn, rid)
        if any(channels.values()):
            vibe_model_queries.evidence_changed(conn)
        album_tracklists.reassign_source(conn, previous[0], recording)
        refresh_projection(conn, (previous[1], recording))
        recommendation_invalidation.recordings_changed(conn, (previous[1], recording))
    return changed


def prefer_playback(conn, recording, video):
    conn.execute(
        'UPDATE track_sources SET playback_preferred=(video_id=?) '
        'WHERE recording_id=? AND video_id IS NOT NULL AND playback_preferred IS NOT (video_id=?)',
        (video, recording, video))


def write_field(conn, entry, field, value, *, notify=True):
    if field not in FIELDS:
        raise ValueError(f'Invalid track source field: {field}')
    changed = conn.execute(f'UPDATE track_sources SET {field}=? WHERE id=? AND {field} IS NOT ? RETURNING recording_id,video_id',
                           (value, entry, value)).fetchone()
    if changed:
        source_metadata.refresh_entries(conn, (entry,))
        if notify and field in recommendation_invalidation.SOURCE_INPUTS:
            if changed[1] is not None:
                recommendation_invalidation.queue_refresh(conn)
            content_work.for_recording(conn, changed[0])


def refresh_projection(conn, recordings):
    """Refresh the existing mix facts after source metadata has settled."""
    recording_selection.refresh(conn, recordings)


def promote_unresolved(conn, entry_id, video_id, title, artist, *, checked_at):
    row = conn.execute(
        'SELECT recording_id FROM track_sources WHERE id=? AND source_type=?',
        (entry_id, 'unresolved'),
    ).fetchone()
    if row is None:
        return False
    conn.execute(
        "UPDATE track_sources SET source_type='youtube', video_id=?, source_ref=NULL, "
        "title=?, artist=?, orig_title=?, orig_artist=?, metadata_checked_at=? "
        "WHERE id=? AND source_type='unresolved'",
        (video_id, title, artist, title, artist, checked_at, entry_id),
    )
    source_metadata.refresh_entries(conn, (entry_id,))
    recommendation_invalidation.recordings_changed(conn, (row[0],))
    return True


def delete(conn, entry):
    """Retire an exact source and publish changes for its surviving recording."""
    from yt_playlist.core import sqlite as sqlite3
    from yt_playlist.repos import metadata_runtime_state, recommendation_output_records
    from yt_playlist.repos.state_document_files import LOCAL
    row = conn.execute('SELECT recording_id,local_id FROM track_sources WHERE id=?', (entry,)).fetchone()
    if row is None:
        return False
    if recommendation_output_records.retains_entry(conn, entry):
        raise sqlite3.IntegrityError('A saved Radio seed retains this entry')
    before = vibe_model_queries.recording_artists(conn, (row[0],))
    metadata_runtime_state.retire_conflicts(conn, entry=entry)
    conn.execute('DELETE FROM metadata_conflicts WHERE entry_id=?', (entry,))
    conn.execute('DELETE FROM entry_artists WHERE entry_id=?', (entry,))
    conn.execute('DELETE FROM artist_credit_observations WHERE entry_id=?', (entry,))
    conn.execute('DELETE FROM album_item_observations WHERE entry_id=?', (entry,))
    conn.execute('DELETE FROM album_occurrence_sources WHERE entry_id=?', (entry,))
    conn.execute('UPDATE radio_queue_items SET entry_id=NULL WHERE entry_id=?', (entry,))
    conn.execute('UPDATE recordings SET discovery_entry_id=NULL WHERE discovery_entry_id=?', (entry,))
    conn.execute('DELETE FROM track_sources WHERE id=?', (entry,))
    recording_metadata.refresh_recordings(conn, (row[0],))
    recording_metadata.refresh_credits(conn, (row[0],))
    vibe_model_queries.credit_changes(conn, before, vibe_model_queries.recording_artists(conn, before))
    content_work.for_recording(conn, row[0])
    if row[1] is not None:
        LOCAL.clear(conn, 'file:' + row[1])
    refresh_projection(conn, (row[0],))
    recording_library.refresh(conn, (row[0],))
    recommendation_invalidation.recordings_changed(conn, (row[0],), content=False)
    return True


def unresolved_spotify_subjects(conn, limit=200, *, after_id=0):
    rows = [dict(row) for row in conn.execute(
        "SELECT s.id, s.recording_id, s.source_ref, r.effective_title AS title, "
        "r.effective_artist AS artist, s.effective_album AS album, "
        "s.effective_duration_s AS duration_s "
        "FROM track_sources s JOIN recordings r ON r.id=s.recording_id "
        "WHERE s.source_type='unresolved' AND s.source_ref LIKE 'spotify:track:%' "
        "AND r.redirect_recording_id IS NULL AND s.id>? ORDER BY s.id LIMIT ?",
        (after_id, limit),
    )]
    if not rows:
        return []
    marks = in_placeholders([row['id'] for row in rows])
    credits = {}
    for row in conn.execute(
        f'SELECT entry_id, credit FROM entry_artists WHERE entry_id IN ({marks}) ORDER BY entry_id, position',
        [row['id'] for row in rows],
    ):
        credits.setdefault(row['entry_id'], []).append({'name': row['credit']})
    for row in rows:
        if row['id'] in credits:
            row['credits'] = credits[row['id']]
    return rows


def merge_unresolved_recording(conn, previous_recording_id, target_recording_id, *, source, evidence_json):
    from yt_playlist.repos import (
        catalog_keys as catalog,
        listening_calendar_storage,
        prepared_inputs,
    )
    previous = catalog.resolve_recording(conn, previous_recording_id)
    target = catalog.resolve_recording(conn, target_recording_id)
    if previous == target:
        return False
    if conn.execute(
        "SELECT 1 FROM track_sources WHERE recording_id=? AND source_type<>'unresolved' LIMIT 1",
        (previous,),
    ).fetchone():
        return False
    entries = [row[0] for row in conn.execute(
        "SELECT id FROM track_sources WHERE recording_id=? AND source_type='unresolved'",
        (previous,),
    )]
    if any(conn.execute(
        'SELECT 1 FROM playlist_items WHERE track_source_id=? LIMIT 1', (eid,)
    ).fetchone() for eid in entries):
        return False
    conn.execute('DELETE FROM recording_embedding_files WHERE recording_id IN (?,?)', (previous, target))
    group, evidence = prepared_inputs.retire(conn, (previous, target), notify=False)
    conn.execute(
        'UPDATE main.play_events SET recording_id=?, unresolved_subject_key=NULL WHERE recording_id=?',
        (target, previous),
    )
    conn.execute(
        'UPDATE main.listening_observations SET recording_id=?, unresolved_subject_key=NULL WHERE recording_id=?',
        (target, previous),
    )
    aliases = [dict(row) for row in conn.execute(
        'SELECT alias, source FROM recording_aliases WHERE recording_id=?', (previous,))]
    conn.executemany('INSERT OR IGNORE INTO recording_aliases VALUES (?,?,?)',
                     [(row['alias'], target, row['source']) for row in aliases])
    conn.execute('DELETE FROM recording_aliases WHERE recording_id=?', (previous,))
    for eid in entries:
        delete(conn, eid)
    catalog.redirect(conn, previous, target, source, evidence_json)
    listening_calendar_storage.reconcile_recordings(conn, {previous, target}, notify=False)
    recording_library.refresh(conn, {previous, target})
    recommendation_invalidation.queue_refresh(conn)
    prepared_inputs.publish_changes(conn, group=group, evidence=evidence)
    return True



