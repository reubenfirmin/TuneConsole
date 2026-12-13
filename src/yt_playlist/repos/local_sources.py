"""Publish registered audio to the shared recording catalog."""
import json
import hashlib
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from yt_playlist.core.local_source_policy import (
    SCAN_CHECKPOINT, artwork_url, confirmed_source, display_metadata,
    local_changes, source_available, valid_saved_association,
)
from yt_playlist.core.metadata_values import has_corrected_field
from yt_playlist.repos import (
    album_memberships,
    album_tracklists,
    content_work,
    rating_observations,
    recording_metadata,
    source_metadata,
    track_sources,
)
from yt_playlist.repos import recommendation_invalidation, vibe_model_queries
from yt_playlist.repos import local_document_state
from yt_playlist.repos import album_catalog, metadata_runtime, recording_library, album_note_requests
from yt_playlist.repos.base import Repo, lookup_read, snapshot_read, synchronized
from yt_playlist.util.thumbnails import is_placeholder_art
from yt_playlist.util.musicbrainz_ids import WORK_MATCHER_VERSION
from yt_playlist.repos.recording_relationships import offer_musicbrainz_composition
from yt_playlist.repos.recording_reviews import musicbrainz_targets_for_sources, youtube_link_unlinked
from yt_playlist.core.sql import chunked, in_placeholders
CONFIG_KEY = 'local_music'
ORIGIN = 'local_music'


def _stored_file(identity, row, *, present=True):
    return {'local_id': identity, 'local_root': row['root'],
            'local_path': str(Path(row['root']) / row['file']),
            'local_file': {'revision': row['revision'], 'details': {
                key: value for key, value in row.items() if key not in ('root', 'file', 'revision')}},
            'local_present': int(present)}


def _read_file(conn, source):
    document = local_document_state.file_facts(conn, source)['local_file']
    return {**document['details'], 'root': source['local_root'],
            'file': str(Path(source['local_path']).relative_to(source['local_root'])),
            'revision': document['revision']}


def load(conn, now):
    """Read folder configuration and source-owned file facts."""
    config = json.loads(local_document_state.get(conn, CONFIG_KEY) or '{}')
    files, missing = {}, {}
    for source in conn.execute('SELECT s.*,' + local_document_state.FILE_COLUMNS + ' FROM track_sources s '
            + local_document_state.FILE_JOIN + " WHERE s.source_type='local' ORDER BY s.local_root,s.local_path,s.id"):
        identity = source['local_id']
        row = _read_file(conn, source)
        (files if source['local_present'] else missing)[identity] = row
    return {**config, 'files': files, 'missing_files': missing}


def media_source(conn, identity, now):
    """The source row authorizes serving; settings alone never authorize a file."""
    source = conn.execute('SELECT s.*,' + local_document_state.FILE_COLUMNS + ' FROM track_sources s '
                          + local_document_state.FILE_JOIN + " WHERE s.local_id=? AND s.source_type='local'",
                          (identity,)).fetchone()
    if source is not None:
        return {**_read_file(conn, source), '_available': bool(source['available'])} if source['local_present'] else None
    return None


def refresh(conn, now):
    snapshot = load(conn, now)
    if 'folders' in snapshot:
        publish(conn, snapshot, now)


def registered_sources(conn, identities=None):
    if identities is not None and not identities:
        return {}
    condition, params = '', ()
    if identities is not None:
        placeholders = in_placeholders(identities)
        condition = f'AND s.local_id IN ({placeholders})'
        params = tuple(identities)
    return {row['registered_id']: row for row in conn.execute(f'''
        SELECT s.*,s.local_id AS registered_id,
               count(a.entry_id)>0 AS credited FROM track_sources s
        LEFT JOIN entry_artists a ON a.entry_id=s.id
        WHERE s.source_type='local' {condition}
        GROUP BY s.id
    ''', params)}


def _album_key(row):
    display = display_metadata(row)
    title, artist = display['album'], display['artist']
    if not title:
        return None
    return 'local-' + uuid5(NAMESPACE_URL,
        f'tuneconsole:local-album:{(artist.casefold(), title.casefold())}').hex


def publish_albums(conn, snapshot, now, *, only_keys=None, notify=True):
    """Publish tagged file groups as ordinary albums of recording occurrences.

    A tag group that is fully covered by an existing YouTube release shares that
    release. Otherwise it has an album row in the same catalog, with a local
    provider key only for stable lookup. Playback always uses its recording IDs.
    """
    scoped = set(only_keys) if only_keys is not None else None
    groups = {}
    needed_identities = set() if scoped is not None else None
    candidate_rows = []
    for collection in ('missing_files', 'files'):
        for identity, row in snapshot.get(collection, {}).items():
            if row['root'] not in snapshot.get('folders', {}):
                continue
            key = _album_key(row)
            if key is None or (scoped is not None and key not in scoped):
                continue
            candidate_rows.append((identity, row, key))
            if needed_identities is not None:
                needed_identities.add(identity)
    sources = registered_sources(conn, needed_identities) if (scoped is None or needed_identities) else {}
    for identity, row, key in candidate_rows:
        source = sources.get(identity)
        if source is None:
            continue
        display = display_metadata(row)
        group = groups.setdefault(key, {'title': display['album'], 'artist': display['artist'],
                                        'year': display['year'] or source['mb_year'], 'entries': []})
        group['entries'].append(source)

    active = set(groups)
    youtube_albums = {row[0] for row in conn.execute(
        "SELECT album_id FROM album_provider_ids WHERE provider='youtube'")}
    local_by_key = {}
    local_keys_by_album = {}
    for provider_id, aid in conn.execute(
            "SELECT provider_id,album_id FROM album_provider_ids WHERE provider='local'"):
        local_by_key[provider_id] = aid
        local_keys_by_album.setdefault(aid, set()).add(provider_id)

    yt_candidates_by_title = {}
    yt_album_members = {}
    group_titles = list(dict.fromkeys(group['title'] for group in groups.values()))
    candidate_ids = set()
    for batch in chunked(group_titles):
        marks = in_placeholders(batch)
        for aid, title in conn.execute(
                'SELECT DISTINCT a.id,a.title FROM albums a JOIN album_provider_ids p '
                f"ON p.album_id=a.id AND p.provider='youtube' WHERE a.title COLLATE NOCASE IN ({marks})",
                batch):
            yt_candidates_by_title.setdefault(title.casefold(), []).append(aid)
            candidate_ids.add(aid)
    if candidate_ids:
        ordered_candidates = sorted(candidate_ids)
        for batch in chunked(ordered_candidates):
            marks = in_placeholders(batch)
            for aid, rid in conn.execute(
                    'SELECT DISTINCT t.album_id,COALESCE(s.recording_id,t.recording_id) '
                    'FROM album_tracks t LEFT JOIN track_sources s ON s.id=t.entry_id '
                    f'WHERE t.album_id IN ({marks})', batch):
                yt_album_members.setdefault(aid, set()).add(rid)

    from yt_playlist.repos import recording_library
    library_albums = candidate_ids | {aid for key, aid in local_by_key.items() if scoped is None or key in scoped}
    if scoped is None:
        library_albums.update(row[0] for row in conn.execute(
            "SELECT DISTINCT album_id FROM album_item_observations WHERE provider='local'"))
    library_previous = recording_library.affected(conn, albums=library_albums,
        entries=(source['id'] for source in sources.values()) if scoped is not None else ())

    all_entry_ids = list(dict.fromkeys(
        source['id'] for group in groups.values() for source in group['entries']))
    genres_by_entry = {}
    for batch in chunked(all_entry_ids):
        marks = in_placeholders(batch)
        genres_by_entry.update(conn.execute(
            f'SELECT id,genre FROM catalog_tracks WHERE id IN ({marks})', batch))

    evidence = False
    for key, group in groups.items():
        entries = sorted(group['entries'], key=lambda row: (row['title'].casefold(), row['local_id']))
        recordings = {row['recording_id'] for row in entries}
        candidate = None
        for aid in yt_candidates_by_title.get(group['title'].casefold(), ()):
            if recordings <= yt_album_members.get(aid, set()):
                candidate = aid
                break
        prev_album = local_by_key.get(key)
        album_id = candidate or (prev_album if prev_album is not None and prev_album not in youtube_albums else None)
        if album_id is None:
            album_id = conn.execute('INSERT INTO albums(title,artist,metadata_rank) VALUES (?,?,1)',
                                    (group['title'], group['artist'])).lastrowid
        other_local = bool(local_keys_by_album.get(album_id, set()) - {key})
        proof = hashlib.sha256(json.dumps(sorted(recordings)).encode()).hexdigest() if other_local else None
        if prev_album is None:
            conn.execute("INSERT INTO album_provider_ids(provider,provider_id,album_id,is_primary,equivalence_digest,verified_at) "
                         "VALUES ('local',?,?,?,?,?)",
                         (key, album_id, int(not other_local), proof, now if other_local else None))
            local_by_key[key] = album_id
            local_keys_by_album.setdefault(album_id, set()).add(key)
        elif prev_album != album_id:
            # A destination with its own preferred ID cannot accept a second one,
            # even briefly. Keep the proof with the incoming alias.
            if other_local:
                conn.execute("UPDATE album_provider_ids SET is_primary=0,equivalence_digest=?,verified_at=? "
                             "WHERE provider='local' AND provider_id=?", (proof, now, key))
            album_note_requests.reassociate(conn, prev_album, album_id, provider='local', provider_id=key)
            if not other_local:
                conn.execute("UPDATE album_provider_ids SET is_primary=1,equivalence_digest=NULL,verified_at=NULL "
                             "WHERE provider='local' AND provider_id=?", (key,))
            remaining = local_keys_by_album[prev_album]
            remaining.remove(key)
            if remaining:
                conn.execute("UPDATE album_provider_ids SET is_primary=1 "
                             "WHERE provider='local' AND provider_id=? AND NOT EXISTS ("
                             "SELECT 1 FROM album_provider_ids WHERE provider='local' AND album_id=? AND is_primary=1)",
                             (min(remaining), prev_album))
            local_by_key[key] = album_id
            local_keys_by_album.setdefault(album_id, set()).add(key)
            evidence |= conn.execute(
                "UPDATE albums SET current_tracklist_id=NULL WHERE id=? AND current_tracklist_id IN ("
                "SELECT id FROM album_tracklists WHERE album_id=? AND provider='local' AND provider_id=?)",
                (prev_album, prev_album, key)).rowcount > 0
            for publication, in conn.execute("SELECT id FROM album_tracklists WHERE album_id=? AND provider='local' AND provider_id=?",
                                              (prev_album, key)).fetchall():
                album_tracklists.move(conn, publication, album_id)
            if (candidate is not None and prev_album not in youtube_albums
                    and conn.execute('SELECT 1 FROM album_provider_ids WHERE album_id=? LIMIT 1',
                                     (prev_album,)).fetchone() is None):
                retired = prev_album
                album_memberships.merge(conn, album_id, retired)
                evidence |= album_tracklists.merge(conn, album_id, retired, notify=False)
                conn.execute('UPDATE albums SET canonical_album_id=? WHERE canonical_album_id=?',
                             (album_id, retired))
                conn.execute('UPDATE albums SET canonical_album_id=?,merged_at=? WHERE id=?',
                             (album_id, now, retired))
        if candidate is not None:
            for source in entries:
                evidence |= album_tracklists.associate(conn, album_id, source['id'], 'local', last_seen=now, notify=False)
            if conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?',
                            (album_id,)).fetchone()[0] is not None:
                continue
        else:
            genre = next((value for source in entries if (value := genres_by_entry.get(source['id']))), None)
            year = group['year'] or None
            previous = album_note_requests.inputs(conn, album_id)
            updated = conn.execute(
                'UPDATE albums SET title=?,artist=?,year=?,unresolved_genre=? WHERE id=? '
                'AND (title IS NOT ? OR artist IS NOT ? OR year IS NOT ? OR unresolved_genre IS NOT ?)',
                (group['title'], group['artist'], year, genre, album_id,
                 group['title'], group['artist'], year, genre)).rowcount
            if updated:
                album_note_requests.refresh_inputs(conn, album_id, previous)
        current = [row[0] for row in conn.execute('''SELECT s.entry_id FROM albums a
            JOIN album_track_occurrences o ON o.tracklist_id=a.current_tracklist_id
            JOIN album_occurrence_sources s ON s.occurrence_id=o.id AND s.provider='local'
            WHERE a.id=? ORDER BY o.position''',
            (album_id,))]
        if current == [source['id'] for source in entries]:
            continue
        tracklist = album_tracklists.begin(conn, album_id, key, provider='local',
            expected_count=len(entries), fetched_at=now)
        for position, source in enumerate(entries):
            album_tracklists.occurrence(conn, tracklist, entry_id=source['id'], position=position)
        evidence |= album_tracklists.finish(conn, tracklist, complete=True, notify=False)
        evidence |= album_tracklists.collect(conn, provider='local', provider_id=key, notify=False)

    stale_albums = [(aid,) for provider_id, aid in local_by_key.items()
                    if (scoped is None or provider_id in scoped)
                    and provider_id not in active and aid not in youtube_albums]
    if stale_albums:
        evidence |= conn.executemany('UPDATE albums SET current_tracklist_id=NULL WHERE id=? '
                                    'AND current_tracklist_id IS NOT NULL', stale_albums).rowcount > 0
    if scoped is None:
        desired = {(local_by_key[key], source['id']) for key, group in groups.items()
                   if key in local_by_key and local_by_key[key] in youtube_albums
                   for source in group['entries']}
        stale_observations = [
            (row['album_id'], row['entry_id'])
            for row in conn.execute("SELECT album_id,entry_id FROM album_item_observations WHERE provider='local'")
            if (row['album_id'], row['entry_id']) not in desired
        ]
    else:
        touched_yt_albums = {local_by_key[key] for key in scoped
                             if key in local_by_key and local_by_key[key] in youtube_albums}
        touched_entries = {source['id'] for source in sources.values()}
        stale_observations = []
        if touched_yt_albums or touched_entries:
            desired = {(local_by_key[key], source['id']) for key, group in groups.items()
                       if key in local_by_key and local_by_key[key] in youtube_albums
                       for source in group['entries']}
            for row in conn.execute("SELECT album_id,entry_id FROM album_item_observations WHERE provider='local'"):
                pair = (row['album_id'], row['entry_id'])
                if (pair[0] in touched_yt_albums or pair[1] in touched_entries) and pair not in desired:
                    stale_observations.append(pair)
    if stale_observations:
        evidence |= conn.executemany(
            "DELETE FROM album_item_observations WHERE album_id=? AND entry_id=? AND provider='local'",
            stale_observations).rowcount > 0
    library_albums.update(local_by_key[key] for key in groups)
    recording_library.refresh(conn, library_previous | recording_library.affected(conn, albums=library_albums),
                              saved=False, listened=False)
    published = bool(groups or stale_albums or stale_observations)
    if notify and published:
        recommendation_invalidation.queue_refresh(conn)
    if evidence:
        vibe_model_queries.evidence_changed(conn)
    return published


def publish(conn, snapshot, now, *, finish_scan=False, previous=None, changes=None):
    folders = snapshot.get('folders', {})
    changes = changes or local_changes(snapshot, previous)
    before, after, affected = changes.before, changes.after, changes.affected
    sources = registered_sources(conn, affected)
    from yt_playlist.repos import recording_library
    library_entries = {row['id'] for row in sources.values()}
    library_previous = recording_library.affected(conn, entries=library_entries)
    library_keys = set()
    availability_only = set()
    if previous is not None:
        # A review, edit or rescan may have landed during matching. Keep the
        # current file and still apply independent results for other files.
        for identity in tuple(sources.keys() & before.keys()):
            source = sources[identity]
            saved = _read_file(conn, source)
            if source['local_present'] and saved == before[identity][0]:
                continue
            sources.pop(identity)
            affected.discard(identity)
            changes.metadata.pop(identity, None)
            for key in ('files', 'missing_files'):
                snapshot[key] = snapshot.get(key, {}).copy()
                snapshot[key].pop(identity, None)
            snapshot['files' if source['local_present'] else 'missing_files'][identity] = saved
            after.pop(identity, None)
        availability_only = {identity for identity in affected & before.keys() & after.keys()
                             if before[identity] == after[identity] and identity in sources
                             and sources[identity]['local_present']
                             and sources[identity]['library_origin'] is not None}
    registered = [(identity, *facts) for identity, facts in after.items()]
    references = {match['recording_id'] for identity, _, _, match in registered
                  if match and (affected is None or identity in affected)
                  and identity not in availability_only}
    targets = musicbrainz_targets_for_sources(conn, references) if references else {}
    resolved = set()
    credits = []
    origins_changed = set()
    source_targets = {}
    changed = False
    reassociated = False
    albums_changed = False
    affected_album_keys = set() if previous is not None else None
    availability_updates = []
    artwork_retries = []
    entries_to_save = []
    refreshed_entries = set()
    moved_recordings = set()
    for identity, row, origin, match in registered:
        if affected is not None and identity not in affected:
            continue
        source = sources.pop(identity, None)
        if identity in availability_only:
            available = int(source_available(row, folders[row['root']]))
            if source['available'] != available:
                availability_updates.append((available, source['id'], available))
            continue
        reference = match['recording_id'] if match else origin
        display = display_metadata(row)
        if reference not in targets:
            targets[reference] = _recording(conn, reference, display, match, now)
        recording = targets[reference]
        if association := confirmed_source(row):
            recording = _source_recording(conn, row, association, now) or recording
        source_targets[identity] = recording
        if match and (composition := match.get('composition')):
            candidate = {'scheme': 'musicbrainz', 'recording_reference': reference,
                         'work_reference': composition['reference'], 'matcher_version': WORK_MATCHER_VERSION,
                         **composition}
            offer_musicbrainz_composition(conn, recording, candidate, now)
        local = _stored_file(identity, row)
        if source is None:
            entry = track_sources.create(conn, recording, None, None, row.get('title'),
                                         row.get('artist'), local=local)
            origins_changed.add(origin)
        else:
            entry = source['id']
            document = local.pop('local_file')
            if (source['source_type'] != 'local' or source['source_ref'] is not None
                    or any(source[column] != value for column, value in local.items())):
                conn.execute("UPDATE track_sources SET source_type='local',source_ref=NULL," +
                             ','.join(column + '=?' for column in local) +
                             ' WHERE id=?', (*local.values(), entry))
            local_document_state.write_file(conn, identity, document)
            if source['recording_id'] != recording:
                origins_changed.add(origin)
                conn.execute('DELETE FROM track_source_artwork_releases WHERE entry_id=?', (entry,))
                conn.execute('UPDATE track_sources SET artwork_status=NULL,'
                             'artwork_failures=NULL,artwork_retry_at=NULL,artwork_error=NULL WHERE id=?', (entry,))
                subjects = conn.execute('SELECT recording_id,unresolved_subject_key FROM play_events '
                    'WHERE local_entry_id=? AND local_recording_reference=? AND recording_id IS NOT ?',
                    (entry, origin, recording)).fetchall()
                library_previous.update(row[0] for row in subjects if row[0] is not None)
                library_keys.update(row[1] for row in subjects if row[1] is not None)
                conn.execute('''UPDATE play_events SET recording_id=?
                    WHERE local_entry_id=? AND local_recording_reference=? AND recording_id IS NOT ?''',
                    (recording, entry, origin, recording))
        if match and reference not in resolved:
            _resolve_listening(conn, reference, recording)
            resolved.add(reference)
        available = int(source_available(row, folders[row['root']]))
        art = artwork_url(identity, row)
        if (not art and source is not None and source['recording_id'] == recording
                and source['thumbnail'] and not source['thumbnail'].startswith('/local-artwork/')):
            art = source['thumbnail']
        values = (recording, display['title'], display['artist'], row.get('title'), row.get('artist'),
                  display['album'] or None, row.get('duration') or None, available,
                  art, display['year'] or None)
        updated = conn.execute('''
            UPDATE track_sources SET
                (recording_id,title,artist,orig_title,orig_artist,album,duration_s,available,thumbnail,mb_year)
                =(?,?,?,?,?,?,?,?,?,?)
            WHERE id=? AND
                (recording_id,title,artist,orig_title,orig_artist,album,duration_s,available,thumbnail,mb_year)
                IS NOT (?,?,?,?,?,?,?,?,?,?)
        ''', (*values, entry, *values))
        if updated.rowcount:
            refreshed_entries.add(entry)
        if source is not None and source['recording_id'] != recording:
            moved_recordings.update((source['recording_id'], recording))
            album_tracklists.reassign_source(conn, entry, recording)
            reassociated = True
        # Use the ordinary artwork worker after sound has established identity.
        # No network request blocks file publication or the Local page. Keep its
        # success/miss/retry state instead of retrying on every scan.
        releases = (match or {}).get('release_references') or ([match['release_reference']]
                    if match and match.get('release_reference') else [])
        if releases and not artwork_url(identity, row):
            artwork_retries.append((entry, releases))
        if source is None or source['library_origin'] is None:
            entries_to_save.append(entry)
        artist = match['artist'] if match and match.get('artist') else display['artist']
        if artist and (source is None or not source['credited'] or source['recording_id'] != recording or updated.rowcount):
            credits.append((entry, artist, (match or {}).get('artist_credit') or [{'name': artist}],
                            'musicbrainz' if match else 'local-file'))
        changed |= bool(updated.rowcount or source is None or source['library_origin'] is None)
        album_field_changed = (
            source is None or source['library_origin'] is None
            or source['recording_id'] != recording
            or source['title'] != display['title']
            or source['artist'] != display['artist']
            or source['album'] != (display['album'] or None)
            or source['mb_year'] != (display['year'] or None)
        )
        if album_field_changed:
            albums_changed = True
            if affected_album_keys is not None:
                if (after_key := _album_key(row)) is not None:
                    affected_album_keys.add(after_key)
                prev_entry = before.get(identity)
                if prev_entry is not None and (before_key := _album_key(prev_entry[0])) is not None:
                    affected_album_keys.add(before_key)

    if availability_updates:
        cur = conn.executemany(
            'UPDATE track_sources SET available=? WHERE id=? AND available IS NOT ?',
            availability_updates)
        changed |= bool(cur.rowcount)
        refreshed_entries.update(entry for _, entry, _ in availability_updates)
    if artwork_retries:
        for entry_id, release_ids in artwork_retries:
            cleaned = [str(rid).strip() for rid in release_ids if str(rid).strip()]
            if cleaned and conn.execute(
                "UPDATE track_sources SET artwork_status='retry',"
                "artwork_retry_at=0 WHERE id=? AND artwork_status IS NULL",
                (entry_id,),
            ).rowcount:
                conn.execute('DELETE FROM track_source_artwork_releases WHERE entry_id=?', (entry_id,))
                conn.executemany(
                    'INSERT INTO track_source_artwork_releases(entry_id,position,release_id) VALUES (?,?,?)',
                    [(entry_id, pos, rid) for pos, rid in enumerate(cleaned)],
                )
    if entries_to_save:
        track_sources.save_to_library(conn, tuple(entries_to_save), now, origin=ORIGIN)

    # A shared local-only vote can move with its exact audio when every copy
    # resolves to the same recording. Conflicting verification stays separate.
    destinations = {}
    existing = None
    for identity, _, origin, match in registered:
        if origin in origins_changed:
            reference = match['recording_id'] if match else origin
            if identity in source_targets:
                target = source_targets[identity]
            elif reference in targets:
                target = targets[reference]
            else:
                if existing is None:
                    existing = registered_sources(conn, {row[0] for row in registered if row[2] in origins_changed})
                target = existing[identity]['recording_id']
            destinations.setdefault(origin, set()).add(target)
    for origin, recordings in destinations.items():
        if len(recordings) == 1:
            recording, = recordings
            rating_observations.resolve_device_recording(conn, origin, recording, notify=False)

    # Keep the exact source ID for a returning file or an undone review decision.
    inactive = [row['id'] for row in sources.values() if row['library_origin'] is not None or row['available']]
    conn.executemany('UPDATE track_sources SET library_origin=NULL,library_added_at=NULL,available=0,local_present=0 WHERE id=?',
                     ((entry,) for entry in inactive))
    refreshed_entries.update(inactive)
    if refreshed_entries:
        source_metadata.refresh_entries(conn, refreshed_entries)
    if moved_recordings:
        recording_metadata.refresh_recordings(conn, moved_recordings)
        recording_metadata.refresh_credits(conn, moved_recordings)
    for identity, row in snapshot.get('missing_files', {}).items():
        if source := sources.get(identity):
            if previous is None or previous.get('missing_files', {}).get(identity) != row:
                local = _stored_file(identity, row, present=False)
                document = local.pop('local_file')
                conn.execute('UPDATE track_sources SET ' + ','.join(column + '=?' for column in local) +
                             ' WHERE id=?', (*local.values(), source['id']))
                local_document_state.write_file(conn, identity, document)
    has_local_albums = conn.execute(
        "SELECT 1 FROM album_provider_ids WHERE provider='local' LIMIT 1").fetchone() is not None
    published_albums = False
    if inactive or not has_local_albums:
        published_albums = publish_albums(conn, snapshot, now, notify=False)
    elif albums_changed:
        published_albums = publish_albums(conn, snapshot, now, only_keys=affected_album_keys, notify=False)
    config = {key: value for key, value in snapshot.items() if key not in ('files', 'missing_files')}
    if previous is None or config != {k: v for k, v in previous.items() if k not in ('files', 'missing_files')}:
        local_document_state.put(conn, {CONFIG_KEY: json.dumps(config)})
    if finish_scan:
        local_document_state.put(conn, {SCAN_CHECKPOINT: None})
    recording_library.refresh(conn, library_previous | recording_library.affected(
        conn, entries=library_entries | set(entries_to_save)), keys=library_keys)
    track_sources.refresh_projection(conn, library_previous | set(targets.values()) | set(source_targets.values()))
    if reassociated:
        vibe_model_queries.evidence_changed(conn)
    if changed or inactive or published_albums or resolved:
        recommendation_invalidation.queue_refresh(conn)
    return credits


def _resolve_listening(conn, reference, recording):
    from yt_playlist.repos import recording_library
    previous = conn.execute('SELECT recording_id,unresolved_subject_key FROM play_events '
                            'WHERE local_recording_reference=?', (reference,)).fetchall()
    rating_observations.resolve_device_recording(conn, reference, recording, notify=False)
    conn.execute('''UPDATE play_events SET recording_id=?
        WHERE local_recording_reference=? AND recording_id IS NOT ?''', (recording, reference, recording))
    recording_library.refresh_listening(conn, [*previous, (recording, None)])


def _source_recording(conn, row, association, now):
    # Revalidate the observations at publication; status='match' is not proof.
    if not valid_saved_association(row, association):
        return None
    if youtube_link_unlinked(conn, association['video_id']):
        return None
    source = conn.execute("SELECT recording_id FROM track_sources WHERE source_type='youtube' AND video_id=?",
                          (association['video_id'],)).fetchone()
    if source is not None:
        expected = association.get('recording_id')
        return source['recording_id'] if expected is None or source['recording_id'] == expected else None
    if association.get('basis') == 'recording_metadata':
        # Metadata links refer to an existing catalog upload, never an instruction
        # to invent a replacement upload or a MusicBrainz identity.
        return None
    # Import only the explicitly confirmed YouTube source, into its own ordinary
    # recording. Undo can then separate the local source without deleting an
    # YouTube source, its source preference or any listening that happened meanwhile.
    recording = conn.execute('INSERT INTO recordings(identity_key,title,artist,created_at) VALUES (?,?,?,?)',
        ('@youtube:' + association['video_id'], association['title'], association['artist'], now)).lastrowid
    entry = track_sources.create(conn, recording, association['video_id'], None,
                                 association['title'], association['artist'])
    conn.execute('UPDATE track_sources SET duration_s=?,available=1 WHERE id=?',
                 (association['audio']['duration'], entry))
    source_metadata.refresh_entries(conn, (entry,))
    return recording


def _recording(conn, reference, display, match, now):
    key = ('@musicbrainz-recording:' if match else '@local-recording:') + reference
    row = conn.execute('SELECT COALESCE(redirect_recording_id,id) FROM recordings WHERE identity_key=?',
                       (key,)).fetchone()
    metadata = match or display
    if row is not None:
        if not match:
            title, artist, genre = metadata['title'], metadata['artist'], metadata['genre'] or None
            changed = conn.execute('''UPDATE recordings SET title=?,artist=?,
                    unresolved_genre=CASE WHEN genre_key IS NULL THEN ? ELSE unresolved_genre END
                WHERE id=? AND (title IS NOT ? OR artist IS NOT ?
                    OR (genre_key IS NULL AND unresolved_genre IS NOT ?))''',
                (title, artist, genre, row[0], title, artist, genre)).rowcount
            if changed:
                recording_metadata.refresh_recordings(conn, (row[0],))
                content_work.for_recording(conn, row[0])
                recommendation_invalidation.queue_refresh(conn)
        return row[0]
    rec_id = conn.execute('''INSERT INTO recordings(identity_key,title,artist,mb_recording_id,unresolved_genre,created_at)
        VALUES (?,?,?,?,?,?)''', (key, metadata['title'], metadata['artist'], reference if match else None,
                                  None if match else metadata['genre'] or None, now)).lastrowid
    recording_metadata.refresh_recordings(conn, (rec_id,))
    return rec_id


def _local_choice_fields(conn, local_recordings, local_entries):
    """Batch-check explicit choices for @local-recording: subjects in <=3 queries."""
    from yt_playlist.repos import runtime_metadata_choices

    chosen_canonical, chosen_item = set(), set()
    if local_recordings:
        title_code = metadata_runtime.code('title')
        artist_code = metadata_runtime.code('artist')
        current_ops = {}
        rec_ids = list(local_recordings)
        for batch in chunked(rec_ids):
            placeholders = in_placeholders(batch)
            for rec_id, field, operation, priority in conn.execute(
                f"SELECT recording_id, field, operation, "
                f"ROW_NUMBER() OVER (PARTITION BY recording_id, field ORDER BY id DESC) AS priority "
                f"FROM recording_metadata_events "
                f"WHERE recording_id IN ({placeholders}) "
                f"AND operation IN ('edit','resolve','reset') AND field IN ('title','artist')",
                batch,
            ):
                if priority == 1:
                    current_ops[(rec_id, field)] = operation
                    if operation != 'reset':
                        chosen_canonical.add((rec_id, field))
            for rec_id, field in conn.execute(
                f"SELECT DISTINCT s.recording_id, "
                f"CASE c.field WHEN ? THEN 'title' WHEN ? THEN 'artist' END AS field "
                f"FROM track_sources s JOIN {runtime_metadata_choices.VIEW} c ON c.entry_id=s.id "
                f"WHERE s.recording_id IN ({placeholders}) AND c.kind<>0 AND c.field IN (?,?) "
                f"AND (s.corrected_fields_mask & (1 << c.field)) = 0",
                (title_code, artist_code, *batch, title_code, artist_code),
            ):
                if (rec_id, field) not in current_ops:
                    chosen_canonical.add((rec_id, field))
    if local_entries:
        album_code = metadata_runtime.code('album')
        year_code = metadata_runtime.code('mb_year')
        code_to_col = {album_code: 'album', year_code: 'mb_year'}
        entry_ids = list(local_entries)
        for batch in chunked(entry_ids):
            placeholders = in_placeholders(batch)
            for entry_id, code in conn.execute(
                f"SELECT entry_id, field FROM {runtime_metadata_choices.VIEW} "
                f"WHERE entry_id IN ({placeholders}) AND field IN (?,?) AND kind<>0",
                (*batch, album_code, year_code),
            ):
                chosen_item.add((entry_id, code_to_col[code]))
    return chosen_canonical, chosen_item


class LocalSourcesRepo(Repo):
    """Read registered files and publish changes within the catalog writer's transaction."""
    @snapshot_read
    def local_catalog_review_candidates(self, seeds, duration):
        """Show plausible catalog versions, never use them as playback substitutes."""
        if not seeds:
            return []
        scope = recording_library.ENRICHMENT_SQL
        names = ' OR '.join(
            "(searchnorm(c.title) LIKE ? AND searchnorm(c.artist)=?)" for _ in seeds)
        params = [value for title, artist in seeds for value in (title + '%', artist)]
        rows = self.conn.execute(f'''
            SELECT s.video_id,c.recording_id,c.title,c.artist,c.album,c.mb_year AS year,
                   c.thumbnail,c.duration_s AS duration
            FROM track_sources s JOIN catalog_tracks c ON c.id=s.id
            JOIN ({scope}) eligible ON eligible.recording_id=s.recording_id
            WHERE s.source_type='youtube' AND s.effective_available IS NOT 0
              AND ({names})
            ORDER BY ABS(COALESCE(NULLIF(c.duration_s,0),?) - ?),c.id
            LIMIT 8
        ''', (*params, duration or 0, duration or 0))
        return [{**dict(row), 'thumbnail': None if is_placeholder_art(row['thumbnail']) else row['thumbnail']}
                for row in rows]

    @synchronized
    def publish_local_music(self, snapshot, now, *, changes, finish_scan=False, previous=None):
        return publish(self.conn, snapshot, now, finish_scan=finish_scan, previous=previous, changes=changes)

    @synchronized
    def restore_local_albums(self, snapshot, now):
        if not album_catalog.local_provider_present(self.conn):
            with self.conn.atomic(join=True):
                publish_albums(self.conn, snapshot, now)

    @synchronized
    def local_identification_metadata(self, publications):
        if not publications:
            return []
        placeholders = in_placeholders(publications)
        return [(row['id'], publications[row['local_id']]) for row in self.conn.execute(
            f'SELECT id,local_id FROM track_sources WHERE local_id IN ({placeholders})', tuple(publications))]

    @snapshot_read
    def load_local_music(self, now):
        return load(self.conn, now)

    @lookup_read
    def has_local_sources(self):
        return self.conn.execute("SELECT 1 FROM track_sources "
            "WHERE source_type='local' AND local_present=1 LIMIT 1").fetchone() is not None

    @snapshot_read
    def local_youtube_metadata_sources(self, video=None):
        """Read source metadata once; matching must not join normalized names per file."""
        from yt_playlist.repos import catalog_artist_evidence

        videos = tuple(dict.fromkeys((video,) if isinstance(video, str) else (video or ())))
        if videos:
            marks = in_placeholders(videos)
            selection_cte = f'''selected_ids AS MATERIALIZED (
                SELECT id FROM track_sources WHERE source_type='local' AND local_present=1
                UNION
                SELECT id FROM track_sources WHERE source_type='youtube' AND video_id IN ({marks})
            ), '''
            source_from = 'FROM selected_ids sel JOIN track_sources s ON s.id=sel.id'
            source_where = ''
            review_filter = f'AND input_video_id IN ({marks})'
            params = (*videos, *videos)
        else:
            selection_cte = ''
            source_from = 'FROM track_sources s'
            source_where = "WHERE (s.source_type='local' AND s.local_present=1) OR s.source_type='youtube'"
            review_filter = ''
            params = ()
        rows = [dict(row) for row in self.conn.execute(f'''
            WITH {selection_cte}reviews AS (
                SELECT input_video_id,value,COALESCE(review_disposition,'confirmed') disposition,
                       ROW_NUMBER() OVER (PARTITION BY input_video_id ORDER BY id DESC) position
                FROM recording_identifiers
                WHERE scheme='musicbrainz' AND entity_type='recording'
                  {review_filter}
                  AND source IN ('user','audio_verified')
                  AND (review_disposition IN ('confirmed','unlinked') OR status='accepted')
            )
            SELECT s.id source_id,s.local_id,s.source_type,s.recording_id,r.mb_recording_id,
                   {local_document_state.FILE_COLUMNS},
                   s.video_id,r.effective_title AS title,r.effective_artist AS artist,
                   s.effective_album AS album,s.effective_duration_s AS duration,
                   s.effective_artist_browse_id AS artist_browse_id,
                   s.corrected_fields_mask,
                   review.value reviewed_reference,review.disposition
            {source_from}
            JOIN recordings r ON r.id=s.recording_id
            {local_document_state.FILE_JOIN}
            LEFT JOIN reviews review ON review.input_video_id=s.video_id AND review.position=1
            {source_where}
            ORDER BY s.id
        ''', params)]
        credits = catalog_artist_evidence.source_credits(self.conn, [row['source_id'] for row in rows]) if rows else {}
        names = {}
        artist_edited_recordings = set()
        if rows:
            for batch in chunked([row['source_id'] for row in rows]):
                placeholders = in_placeholders(batch)
                for credit in self.conn.execute(
                        f'SELECT entry_id,credit FROM entry_artists WHERE entry_id IN ({placeholders}) '
                        'ORDER BY entry_id,position', batch):
                    names.setdefault(credit['entry_id'], []).append({'name': credit['credit']})
            rec_ids = sorted({row['recording_id'] for row in rows})
            for batch in chunked(rec_ids):
                placeholders = in_placeholders(batch)
                for rec_id, operation, rn in self.conn.execute(
                    f'''SELECT recording_id, operation,
                               ROW_NUMBER() OVER (PARTITION BY recording_id ORDER BY id DESC) AS rn
                        FROM recording_metadata_events
                        WHERE recording_id IN ({placeholders})
                          AND operation IN ('edit','resolve','reset') AND field='artist' ''',
                    batch,
                ):
                    if rn == 1 and operation != 'reset':
                        artist_edited_recordings.add(rec_id)
        for row in rows:
            mask = row.pop('corrected_fields_mask') or 0
            corrected = (row['recording_id'] in artist_edited_recordings
                         or has_corrected_field(mask, 'artist'))
            if not corrected:
                row['performer_ids'] = catalog_artist_evidence.supported_credit(row, credits)
                row['credits'] = names.get(row['source_id'], [])
        return [local_document_state.file_facts(self.conn, row) for row in rows]

    @lookup_read
    def match_still_current(self, row, local):
        video = row['video_id']
        return not youtube_link_unlinked(self.conn, video) and self.conn.execute("""
            SELECT 1 FROM track_sources l JOIN catalog_tracks y ON y.video_id=?
            WHERE l.local_id=? AND l.local_present=1
              AND EXISTS (SELECT 1 FROM collection_file_writes f
                  WHERE f.kind='local-library-state' AND f.owner_id='file:'||l.local_id
                    AND f.file_status='ready' AND f.content_digest=?)
              AND l.recording_id=? AND y.recording_id=? AND y.title IS ? AND y.artist IS ?
              AND y.album IS ? AND y.duration_s IS ?""", (video, local['local_id'],
            local['local_file_digest'], local['recording_id'], row['recording_id'], row['title'], row['artist'],
            row['album'], row['duration'])).fetchone() is not None

    @lookup_read
    def local_media_source(self, identity, now):
        return media_source(self.conn, identity, now)

    @synchronized
    def local_playback_sources(self):
        scope = recording_library.library_playback_sources_sql('local')
        return [dict(row) for row in self.conn.execute(
            f"SELECT id,recording_id,identity_key,video_id,local_id FROM ({scope}) "
            "ORDER BY id")]

    @snapshot_read
    def local_play_counts(self):
        return {row['local_id']: row['plays'] for row in self.conn.execute('''
            SELECT s.local_id, d.plays FROM track_sources s
            JOIN recordings r ON r.id=s.recording_id
            JOIN listening_day_counts d ON d.identity_key=r.identity_key
            WHERE s.source_type='local' AND s.library_origin IS NOT NULL
        ''')}

    def _local_display_metadata_rows(self, recording_ids=None):
        if recording_ids is None:
            return self.conn.execute('''
                SELECT l.id local_entry_id,l.local_id,l.recording_id,r.identity_key,
                       r.effective_title AS title,r.effective_artist AS artist,
                       s.effective_album AS album,s.effective_mb_year AS mb_year,
                       s.effective_thumbnail AS thumbnail
                FROM track_sources l
                JOIN recordings r ON r.id=l.recording_id
                JOIN track_sources s ON s.recording_id=l.recording_id
                WHERE l.source_type='local'
                ORDER BY l.id,(s.id=l.id) DESC,s.playback_preferred DESC,s.id
            ''').fetchall()
        ids = [rid for rid in dict.fromkeys(recording_ids) if rid is not None]
        if not ids:
            return []
        rows = []
        for batch in chunked(ids):
            marks = in_placeholders(batch)
            rows.extend(self.conn.execute(f'''
                SELECT l.id local_entry_id,l.local_id,l.recording_id,r.identity_key,
                       r.effective_title AS title,r.effective_artist AS artist,
                       s.effective_album AS album,s.effective_mb_year AS mb_year,
                       s.effective_thumbnail AS thumbnail
                FROM track_sources l
                JOIN recordings r ON r.id=l.recording_id
                JOIN track_sources s ON s.recording_id=l.recording_id
                WHERE l.source_type='local' AND l.recording_id IN ({marks})
                ORDER BY l.id,(s.id=l.id) DESC,s.playback_preferred DESC,s.id
            ''', batch).fetchall())
        return rows

    def _build_local_display_metadata(self, rows):
        local_recordings, local_entries = set(), set()
        for row in rows:
            if row['identity_key'].startswith('@local-recording:'):
                local_recordings.add(row['recording_id'])
                local_entries.add(row['local_entry_id'])
        chosen_canonical, chosen_item = _local_choice_fields(self.conn, local_recordings, local_entries)
        result = {}
        for row in rows:
            display = result.setdefault(row['local_id'], {'recording_id': row['recording_id']})
            is_unidentified = row['identity_key'].startswith('@local-recording:')
            for field, column in (('title', 'title'), ('artist', 'artist'), ('album', 'album'),
                                  ('year', 'mb_year'), ('thumbnail', 'thumbnail')):
                if is_unidentified:
                    if column in ('title', 'artist') and (row['recording_id'], column) not in chosen_canonical:
                        continue
                    if column in ('album', 'mb_year') and (row['local_entry_id'], column) not in chosen_item:
                        continue
                if field == 'thumbnail' and is_placeholder_art(row[column]):
                    continue
                if field not in display and row[column] not in (None, ''):
                    display[field] = row[column]
        by_recording = {row['recording_id']: row for row in result.values()}
        return result, by_recording

    def _local_display_metadata_cached(self):
        source = getattr(self._store, '_evidence_source', self._store)
        stamp = source.db_epoch(self.conn)
        previous = getattr(source, '_local_display_metadata', None)
        if stamp is not None and previous is not None and previous[0] == stamp:
            return previous[1], previous[2]
        result, by_recording = self._build_local_display_metadata(self._local_display_metadata_rows())
        if stamp is not None:
            source._local_display_metadata = stamp, result, by_recording
        return result, by_recording

    @lookup_read
    def local_display_metadata(self):
        """Share recording presentation with files, without a lookup per file.

        Recording membership is already verified by the publisher. Never borrow
        artwork by title or artist: another version can have the same name.
        """
        return self._local_display_metadata_cached()[0]

    @lookup_read
    def local_display_metadata_by_recording(self, recording_ids=None):
        if recording_ids is None:
            return self._local_display_metadata_cached()[1]
        source = getattr(self._store, '_evidence_source', self._store)
        stamp = source.db_epoch(self.conn)
        previous = getattr(source, '_local_display_metadata', None)
        if stamp is not None and previous is not None and previous[0] == stamp:
            return previous[2]
        return self._build_local_display_metadata(self._local_display_metadata_rows(recording_ids))[1]

    @snapshot_read
    def metadata_for_local(self, local_id) -> dict | None:
        row = self.conn.execute('''SELECT t.id AS track_id
            FROM track_sources s JOIN catalog_tracks t ON t.id=s.id
            WHERE s.source_type='local' AND s.local_id=? AND s.local_present=1''', (local_id,)).fetchone()
        return dict(row) if row else None
