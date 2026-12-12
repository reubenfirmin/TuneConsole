"""Publish registered audio to the shared recording catalog."""
import json
import hashlib
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from yt_playlist.core.local_source_policy import (
    SCAN_CHECKPOINT, artwork_url, confirmed_source, display_metadata,
    local_changes, source_available, valid_saved_association,
)
from yt_playlist.repos import album_memberships, album_tracklists, rating_observations, track_sources, worker_settings
from yt_playlist.repos import recommendation_invalidation
from yt_playlist.util.musicbrainz_ids import WORK_MATCHER_VERSION
from yt_playlist.repos.recording_relationships import (
    musicbrainz_targets_for_sources, offer_musicbrainz_composition, youtube_link_unlinked,
)
from yt_playlist.core.sql import chunked, in_placeholders
CONFIG_KEY = 'local_music'
ORIGIN = 'local_music'


def _stored_file(identity, row, *, present=True):
    return {'local_id': identity, 'local_root': row['root'],
            'local_path': str(Path(row['root']) / row['file']),
            'local_revision': json.dumps(row['revision']),
            'local_details': json.dumps({key: value for key, value in row.items()
                                         if key not in ('root', 'file', 'revision')}),
            'local_present': int(present)}


def _read_file(source):
    return {**json.loads(source['local_details']), 'root': source['local_root'],
            'file': str(Path(source['local_path']).relative_to(source['local_root'])),
            'revision': json.loads(source['local_revision'])}


def load(conn, now):
    """Read folder configuration and source-owned file facts."""
    config = json.loads(worker_settings.read(conn, CONFIG_KEY) or '{}')
    files, missing = {}, {}
    for source in conn.execute("SELECT * FROM track_sources WHERE source_type='local' ORDER BY local_root,local_path,id"):
        identity = source['local_id']
        row = _read_file(source)
        (files if source['local_present'] else missing)[identity] = row
    return {**config, 'files': files, 'missing_files': missing}


def media_source(conn, identity, now):
    """The source row authorizes serving; settings alone never authorize a file."""
    source = conn.execute('SELECT * FROM track_sources WHERE local_id=? AND source_type=\'local\'',
                          (identity,)).fetchone()
    if source is not None:
        return {**_read_file(source), '_available': bool(source['available'])} if source['local_present'] else None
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


def publish_albums(conn, snapshot, now, *, only_keys=None):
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

    all_entry_ids = list(dict.fromkeys(
        source['id'] for group in groups.values() for source in group['entries']))
    genres_by_entry = {}
    for batch in chunked(all_entry_ids):
        marks = in_placeholders(batch)
        genres_by_entry.update(conn.execute(
            f'SELECT id,genre FROM catalog_tracks WHERE id IN ({marks})', batch))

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
            conn.execute("UPDATE album_provider_ids SET album_id=?,is_primary=?,equivalence_digest=?,verified_at=? "
                         "WHERE provider='local' AND provider_id=?",
                         (album_id, int(not other_local), proof, now if other_local else None, key))
            local_keys_by_album.get(prev_album, set()).discard(key)
            local_by_key[key] = album_id
            local_keys_by_album.setdefault(album_id, set()).add(key)
            conn.execute(
                "UPDATE albums SET current_tracklist_id=NULL WHERE id=? AND current_tracklist_id IN ("
                "SELECT id FROM album_tracklists WHERE album_id=? AND provider='local' AND provider_id=?)",
                (prev_album, prev_album, key))
            conn.execute(
                "UPDATE album_tracklists SET album_id=? WHERE album_id=? AND provider='local' AND provider_id=?",
                (album_id, prev_album, key))
            if (candidate is not None and prev_album not in youtube_albums
                    and conn.execute('SELECT 1 FROM album_provider_ids WHERE album_id=? LIMIT 1',
                                     (prev_album,)).fetchone() is None):
                retired = prev_album
                album_memberships.merge(conn, album_id, retired)
                album_tracklists.merge(conn, album_id, retired)
                conn.execute('UPDATE albums SET canonical_album_id=? WHERE canonical_album_id=?',
                             (album_id, retired))
                conn.execute('UPDATE albums SET canonical_album_id=?,merged_at=? WHERE id=?',
                             (album_id, now, retired))
        if candidate is not None:
            for source in entries:
                album_tracklists.associate(conn, album_id, source['id'], 'local', last_seen=now)
            if conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?',
                            (album_id,)).fetchone()[0] is not None:
                continue
        else:
            genre = next((value for source in entries if (value := genres_by_entry.get(source['id']))), None)
            conn.execute('UPDATE albums SET title=?,artist=?,year=?,unresolved_genre=? WHERE id=?',
                         (group['title'], group['artist'], group['year'] or None, genre, album_id))
        current = [row[0] for row in conn.execute('''SELECT s.entry_id FROM albums a
            JOIN album_track_occurrences o ON o.tracklist_id=a.current_tracklist_id
            JOIN album_occurrence_sources s ON s.occurrence_id=o.id WHERE a.id=? ORDER BY o.position''',
            (album_id,))]
        if current == [source['id'] for source in entries]:
            continue
        tracklist = album_tracklists.begin(conn, album_id, key, provider='local',
            expected_count=len(entries), fetched_at=now)
        for position, source in enumerate(entries):
            album_tracklists.occurrence(conn, tracklist, entry_id=source['id'], position=position)
        album_tracklists.finish(conn, tracklist, complete=True)
        album_tracklists.collect(conn, provider='local', provider_id=key)

    stale_albums = [(aid,) for provider_id, aid in local_by_key.items()
                    if (scoped is None or provider_id in scoped)
                    and provider_id not in active and aid not in youtube_albums]
    if stale_albums:
        conn.executemany('UPDATE albums SET current_tracklist_id=NULL WHERE id=?', stale_albums)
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
        conn.executemany(
            "DELETE FROM album_item_observations WHERE album_id=? AND entry_id=? AND provider='local'",
            stale_observations)


def publish(conn, snapshot, now, *, finish_scan=False, previous=None, changes=None):
    folders = snapshot.get('folders', {})
    changes = changes or local_changes(snapshot, previous)
    before, after, affected = changes.before, changes.after, changes.affected
    sources = registered_sources(conn, affected)
    availability_only = set()
    if previous is not None:
        # A review, edit or rescan may have landed during matching. Keep the
        # current file and still apply independent results for other files.
        for identity in tuple(sources.keys() & before.keys()):
            source = sources[identity]
            saved = _read_file(source)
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
    albums_changed = False
    affected_album_keys = set() if previous is not None else None
    availability_updates = []
    artwork_retries = []
    entries_to_save = []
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
            if (source['source_type'] != 'local' or source['source_ref'] is not None
                    or any(source[column] != value for column, value in local.items())):
                conn.execute("UPDATE track_sources SET source_type='local',source_ref=NULL," +
                             ','.join(column + '=?' for column in local) +
                             ' WHERE id=?', (*local.values(), entry))
            if source['recording_id'] != recording:
                origins_changed.add(origin)
                conn.execute('UPDATE track_sources SET artwork_release_ids=NULL,artwork_status=NULL,'
                             'artwork_failures=NULL,artwork_retry_at=NULL,artwork_error=NULL WHERE id=?', (entry,))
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
        # Use the ordinary artwork worker after sound has established identity.
        # No network request blocks file publication or the Local page. Keep its
        # success/miss/retry state instead of retrying on every scan.
        releases = (match or {}).get('release_references') or ([match['release_reference']]
                    if match and match.get('release_reference') else [])
        if releases and not artwork_url(identity, row):
            artwork_retries.append((json.dumps(releases), entry))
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
    if artwork_retries:
        conn.executemany(
            "UPDATE track_sources SET artwork_release_ids=?,artwork_status='retry',"
            "artwork_retry_at=0 WHERE id=? AND artwork_status IS NULL",
            artwork_retries)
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
            rating_observations.resolve_device_recording(conn, origin, recording)

    # Keep the exact source ID for a returning file or an undone review decision.
    inactive = [row['id'] for row in sources.values() if row['library_origin'] is not None or row['available']]
    conn.executemany('UPDATE track_sources SET library_origin=NULL,library_added_at=NULL,available=0,local_present=0 WHERE id=?',
                     ((entry,) for entry in inactive))
    if changed or inactive:
        recommendation_invalidation.queue_refresh(conn)
    for identity, row in snapshot.get('missing_files', {}).items():
        if source := sources.get(identity):
            if previous is None or previous.get('missing_files', {}).get(identity) != row:
                local = _stored_file(identity, row, present=False)
                conn.execute('UPDATE track_sources SET ' + ','.join(column + '=?' for column in local) +
                             ' WHERE id=?', (*local.values(), source['id']))
    has_local_albums = conn.execute(
        "SELECT 1 FROM album_provider_ids WHERE provider='local' LIMIT 1").fetchone() is not None
    if inactive or not has_local_albums:
        publish_albums(conn, snapshot, now)
    elif albums_changed:
        publish_albums(conn, snapshot, now, only_keys=affected_album_keys)
    config = {key: value for key, value in snapshot.items() if key not in ('files', 'missing_files')}
    if previous is None or config != {k: v for k, v in previous.items() if k not in ('files', 'missing_files')}:
        worker_settings.save(conn, CONFIG_KEY, json.dumps(config))
    if finish_scan:
        worker_settings.save(conn, SCAN_CHECKPOINT, None)
    return credits


def _resolve_listening(conn, reference, recording):
    rating_observations.resolve_device_recording(conn, reference, recording)
    conn.execute('''UPDATE play_events SET recording_id=?
        WHERE local_recording_reference=? AND recording_id IS NOT ?''', (recording, reference, recording))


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
    return recording


def _recording(conn, reference, display, match, now):
    key = ('@musicbrainz-recording:' if match else '@local-recording:') + reference
    row = conn.execute('SELECT COALESCE(redirect_recording_id,id) FROM recordings WHERE identity_key=?',
                       (key,)).fetchone()
    metadata = match or display
    if row is not None:
        if not match:
            title, artist, genre = metadata['title'], metadata['artist'], metadata['genre'] or None
            conn.execute('''UPDATE recordings SET title=?,artist=?,
                    unresolved_genre=CASE WHEN genre_key IS NULL THEN ? ELSE unresolved_genre END
                WHERE id=? AND (title IS NOT ? OR artist IS NOT ?
                    OR (genre_key IS NULL AND unresolved_genre IS NOT ?))''',
                (title, artist, genre, row[0], title, artist, genre))
        return row[0]
    return conn.execute('''INSERT INTO recordings(identity_key,title,artist,mb_recording_id,unresolved_genre,created_at)
        VALUES (?,?,?,?,?,?)''', (key, metadata['title'], metadata['artist'], reference if match else None,
                                  None if match else metadata['genre'] or None, now)).lastrowid
