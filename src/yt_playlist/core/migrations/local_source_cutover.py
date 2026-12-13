"""Finish the installed local registry conversion before normal reads resume."""
import json
from pathlib import Path
from uuid import uuid4

from ..schema_contract import MigrationError
from yt_playlist.core.artist_credits import bind_credit, normalize_credit
from yt_playlist.repos import (
    artist_catalog, local_sources, worker_settings, track_sources, recording_library, rating_observations,
)
from yt_playlist.core.local_source_policy import artwork_url, confirmed_source, display_metadata, local_recordings, source_available
from yt_playlist.repos.recording_reviews import musicbrainz_targets_for_sources
from yt_playlist.repos.recording_relationships import offer_musicbrainz_composition
from yt_playlist.util.musicbrainz_ids import WORK_MATCHER_VERSION
from . import source_locators


NAME = 'retire_local_source_registry'
REGISTRY_KEY = 'local_music_preview'
PREPARATION_KEY = 'local_source_preparation'
PREFIX = 'local-audio:'
OLD_LOCATOR = 'NEW.source_type IS NOT NULL AND NOT COALESCE(('
NEW_LOCATOR = 'NOT COALESCE(('
OLD_ALBUM = "NEW.provider=COALESCE(s.source_type,CASE WHEN s.video_id IS NOT NULL\n                      THEN 'youtube' ELSE 'unresolved' END)"
NEW_ALBUM = 'NEW.provider=s.source_type'


def _stored_file(identity, row, *, present=True):
    """The installed registry's SQL format exists only at this upgrade boundary."""
    return {'local_id': identity, 'local_root': row['root'],
            'local_path': str(Path(row['root']) / row['file']),
            'local_revision': json.dumps(row['revision']),
            'local_details': json.dumps({key: value for key, value in row.items()
                                         if key not in ('root', 'file', 'revision')}),
            'local_present': int(present)}


def _load_files(conn):
    files, missing = {}, {}
    for source in conn.execute("SELECT * FROM track_sources WHERE source_type='local'"):
        row = {**json.loads(source['local_details']), 'root': source['local_root'],
               'file': str(Path(source['local_path']).relative_to(source['local_root'])),
               'revision': json.loads(source['local_revision'])}
        (files if source['local_present'] else missing)[source['local_id']] = row
    return {'files': files, 'missing_files': missing}


def _legacy_observe_credit(conn, entry, display_credit, structured, source, now):
    credit = normalize_credit(display_credit, structured, source)
    artist_ids = [
        artist_catalog.ensure(
            conn,
            item['name'],
            provider=source,
            provider_id=item.get('id') or item.get('browseId'),
        )
        for item in structured
    ]
    bound = bind_credit(credit, artist_ids)
    digest = bound.digest()
    row = conn.execute('SELECT id FROM artist_credits WHERE content_digest=?', (digest,)).fetchone()
    if row:
        credit_id = row[0]
    else:
        members = json.dumps(bound.document()[2], ensure_ascii=False, separators=(',', ':'))
        credit_id = conn.execute(
            'INSERT INTO artist_credits(display_credit,content_digest,members_json) VALUES (?,?,?)',
            (bound.display_credit, digest, members),
        ).lastrowid
    obs_id = conn.execute(
        'INSERT INTO artist_credit_observations('
        'entry_id,credit_id,source,first_seen,last_seen,processing_count,capture_kind,is_capture_head,is_selected'
        ') VALUES (?,?,?,?,?,1,?,1,1)',
        (entry, credit_id, source, now, now, 'capture'),
    ).lastrowid
    for pos, member in enumerate(bound.members):
        conn.execute(
            'INSERT INTO entry_artists(entry_id,position,artist_id,credit,source) VALUES (?,?,?,?,?)',
            (entry, pos, member.artist_id, member.credit_text, source),
        )
    return obs_id


def _legacy_offer_composition(conn, recording, candidate, now):
    work_ref = candidate['work_reference']
    existing = conn.execute(
        "SELECT DISTINCT work_id FROM recording_identifiers "
        "WHERE scheme='musicbrainz' AND value=? AND entity_type='work' "
        "AND status<>'conflicting' AND work_id IS NOT NULL",
        (work_ref,),
    ).fetchall()
    if len(existing) > 1:
        return
    work_id = existing[0][0] if existing else conn.execute(
        'INSERT INTO musical_works(title) VALUES (?)', (candidate['title'].strip(),),
    ).lastrowid
    conn.execute(
        "INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,status,observed_at,work_id) "
        "SELECT ?,'musicbrainz','work',?,'musicbrainz','candidate',?,? WHERE NOT EXISTS ("
        "SELECT 1 FROM recording_identifiers WHERE recording_id=? AND scheme='musicbrainz' AND entity_type='work' "
        "AND value=? AND work_id=? AND source='musicbrainz' AND status='candidate')",
        (recording, work_ref, now, work_id, recording, work_ref, work_id),
    )
    if not conn.execute(
        "SELECT 1 FROM recording_relationships WHERE recording_id=? AND kind='performance_of' AND work_id=?",
        (recording, work_id),
    ).fetchone():
        evidence = json.dumps({**candidate, 'binding': 'Exact recording reference independently confirmed'}, sort_keys=True)
        conn.execute(
            "INSERT INTO recording_relationships("
            "recording_id,kind,work_id,status,source,evidence,matcher_version,observed_at,change_id"
            ") VALUES (?,'performance_of',?,'candidate','musicbrainz',?,?,?,?)",
            (recording, work_id, evidence, candidate['matcher_version'], now, uuid4().hex),
        )


def _publish_registry(conn, snapshot, now):
    """Import registry-only files without calling the current-format publisher."""
    legacy_credits = conn.execute(
        "SELECT 1 FROM pragma_table_info('artist_credits') WHERE name='members_json'"
    ).fetchone() is not None
    legacy_relationships = conn.execute(
        "SELECT 1 FROM pragma_table_info('recording_relationships') WHERE name='evidence'"
    ).fetchone() is not None
    recordings = set()
    registered = list(local_recordings(snapshot))
    present = snapshot.get('files', {})
    missing = {identity: row for identity, row in snapshot.get('missing_files', {}).items()
               if identity not in present}
    registered.extend(local_recordings({**snapshot, 'files': missing, 'missing_files': present}))
    targets = musicbrainz_targets_for_sources(conn, {match['recording_id'] for _, _, _, match in registered if match})
    destinations = {}
    for identity, row, origin, match in registered:
        existing = conn.execute("SELECT recording_id FROM track_sources WHERE source_type='local' AND local_id=?",
                                (identity,)).fetchone()
        if existing is not None:
            destinations.setdefault(origin, set()).add(existing[0])
            continue
        display = display_metadata(row)
        reference = match['recording_id'] if match else origin
        if reference not in targets:
            targets[reference] = local_sources._recording(conn, reference, display, match, now)
        recording = targets[reference]
        if association := confirmed_source(row):
            recording = local_sources._source_recording(conn, row, association, now) or recording
        recordings.add(recording)
        destinations.setdefault(origin, set()).add(recording)
        if match:
            local_sources._resolve_listening(conn, reference, recording)
            if composition := match.get('composition'):
                payload = {
                    'scheme': 'musicbrainz', 'recording_reference': reference,
                    'work_reference': composition['reference'], 'matcher_version': WORK_MATCHER_VERSION,
                    **composition,
                }
                if legacy_relationships:
                    _legacy_offer_composition(conn, recording, payload, now)
                else:
                    offer_musicbrainz_composition(conn, recording, payload, now)
        values = _stored_file(identity, row, present=identity in present)
        values.update(recording_id=recording, source_type='local', title=display['title'],
            artist=display['artist'], orig_title=row.get('title'), orig_artist=row.get('artist'),
            album=display['album'] or None, duration_s=row.get('duration') or None,
            mb_year=display['year'] or None, library_origin='local_music', library_added_at=now,
            available=int(identity in present and source_available(row, snapshot['folders'][row['root']])),
            thumbnail=artwork_url(identity, row))
        releases = (match or {}).get('release_references') or ([match['release_reference']]
                    if match and match.get('release_reference') else [])
        if releases and not values['thumbnail']:
            values.update(artwork_release_ids=json.dumps(releases), artwork_status='retry', artwork_retry_at=0)
        entry = conn.execute('INSERT INTO track_sources(' + ','.join(values) + ') VALUES (' +
            ','.join('?' for _ in values) + ')', tuple(values.values())).lastrowid
        artist = (match or {}).get('artist') or display['artist']
        if artist:
            structured = (match or {}).get('artist_credit') or [{'name': artist}]
            src = 'musicbrainz' if match else 'local-file'
            if legacy_credits:
                _legacy_observe_credit(conn, entry, artist, structured, src, now)
            else:
                artist_catalog.observe(conn, entry, artist, structured, source=src, now=now)
    for origin, targets in destinations.items():
        if len(targets) == 1:
            recording, = targets
            rating_observations.resolve_device_recording(conn, origin, recording, notify=False)
    track_sources.refresh_projection(conn, recordings)
    recording_library.refresh(conn, recordings)
    local_sources.publish_albums(conn, snapshot, now)


def predecessor_trigger(sql, name):
    if name in source_locators.GUARDS:
        return sql.replace(NEW_LOCATOR, OLD_LOCATOR, 1)
    return sql.replace(NEW_ALBUM, OLD_ALBUM, 1)


def _retire_trigger_fallbacks(conn):
    for name in (*source_locators.GUARDS, *source_locators.ALBUM_GUARDS):
        row = conn.execute("SELECT sql FROM sqlite_schema WHERE type='trigger' AND name=?", (name,)).fetchone()
        if row is None:
            raise MigrationError(f'Missing source trigger: {name}')
        old, new = ((OLD_LOCATOR, NEW_LOCATOR) if name in source_locators.GUARDS
                    else (OLD_ALBUM, NEW_ALBUM))
        if old not in row[0]:
            raise MigrationError(f'Unexpected source trigger: {name}')
        conn.execute(f'DROP TRIGGER {name}')
        conn.execute(row[0].replace(old, new, 1))


def upgrade_registry(snapshot, now):
    """Decode the installed settings format only within the upgrade path."""
    previous_root = snapshot.get('folder')
    updated = snapshot.copy()
    if previous_root:
        for key in ('folder', 'checked', 'indexed', 'unreadable', 'unreadable_files'):
            updated.pop(key, None)
        updated['folders'] = {previous_root: {
            'indexed': len(snapshot.get('files', {})), 'unreadable_files': snapshot.get('unreadable_files', []),
        }}
        updated['files'] = {identity: {**row, 'root': previous_root}
                            for identity, row in snapshot.get('files', {}).items()}
        updated.setdefault('configured_at', now)
    updated.pop('identification_confirmations', None)
    updated.pop('identification_remaining', None)
    if 'at' in updated.get('identity_retry', {}):
        updated.pop('identity_retry')
    for collection in ('files', 'missing_files'):
        if collection in updated:
            updated[collection] = {identity: _upgrade_identification(row)
                                   for identity, row in updated[collection].items()}
    return updated


def _upgrade_identification(row):
    old_fields = ('suggestions', 'recording_reviews', 'identification_checked', 'fingerprint_unavailable')
    match = row.get('identification') or {}
    matcher = match.get('matcher')
    previously_verified = ('verified' not in match and match.get('recording_id')
                           and matcher in ('musicbrainz-confirmed-v1', 'acoustid-musicbrainz-v1'))
    tag_only = 'verified' not in match and matcher == 'musicbrainz-tag-v1'
    if not (previously_verified or tag_only or 'identity_checked' in row or any(field in row for field in old_fields)):
        return row
    updated = {key: value for key, value in row.items() if key not in (*old_fields, 'identity_checked')}
    if previously_verified:
        updated['identification'] = {**match, 'verified': True}
    if tag_only:
        updated.pop('identification')
    if match.get('verified') is False:
        updated.setdefault('identity_evidence', {'reason': 'unverified'})
    return updated


def install(conn, context):
    pending = worker_settings.read(conn, PREPARATION_KEY) != 'complete'
    legacy = (upgrade_registry(json.loads(worker_settings.read(conn, REGISTRY_KEY) or '{}'), context.now)
              if pending else {})
    files = legacy.get('files', {})
    missing = legacy.get('missing_files', {})
    # The migration transaction is the publication boundary. A failed conversion
    # rolls back both the source rows and the ledger entry, ready for retry.
    conn.execute("UPDATE track_sources SET source_type='youtube' WHERE source_type IS NULL AND video_id IS NOT NULL")
    for source in conn.execute("SELECT id,source_ref FROM track_sources WHERE source_type IS NULL AND video_id IS NULL"):
        ref = source['source_ref'] or ''
        identity = ref[len(PREFIX):] if ref.startswith(PREFIX) else None
        row = files.get(identity) or missing.get(identity)
        if row is None:
            conn.execute("UPDATE track_sources SET source_type='unresolved' WHERE id=?", (source['id'],))
            continue
        values = _stored_file(identity, row, present=identity in files)
        conn.execute("UPDATE track_sources SET source_type='local',source_ref=NULL," +
                     ','.join(column + '=?' for column in values) + ' WHERE id=?',
                     (*values.values(), source['id']))
    if pending:
        config = {key: value for key, value in legacy.items() if key not in ('files', 'missing_files')}
        config.update(json.loads(worker_settings.read(conn, local_sources.CONFIG_KEY) or '{}'))
        worker_settings.save(conn, local_sources.CONFIG_KEY, json.dumps(config))
        # The folder document is still in settings at this historical boundary.
        # Current source readers provide the source rows; this upgrade owns the
        # old configuration until local_state_files exports it later.
        snapshot = {**_load_files(conn), **config}
        present = dict(snapshot.get('files', {}))
        absent = dict(snapshot.get('missing_files', {}))
        for identity, row in files.items():
            if identity not in present and identity not in absent:
                present[identity] = row
        for identity, row in missing.items():
            if identity not in present and identity not in absent:
                absent[identity] = row
        snapshot = {**snapshot, 'files': present, 'missing_files': absent}
        if (files or missing) and snapshot.get('folders'):
            _publish_registry(conn, snapshot, context.now)
    _retire_trigger_fallbacks(conn)
    worker_settings.save(conn, REGISTRY_KEY, None)
    worker_settings.save(conn, PREPARATION_KEY, None)


def validate(conn):
    if conn.execute('SELECT 1 FROM track_sources WHERE source_type IS NULL LIMIT 1').fetchone():
        raise MigrationError('Unclassified track sources remain')
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?) LIMIT 1',
                    (REGISTRY_KEY, PREPARATION_KEY)).fetchone():
        raise MigrationError('Retired local source registry remains')
    for name in (*source_locators.GUARDS, *source_locators.ALBUM_GUARDS):
        if name in source_locators.GUARDS and conn.execute(
                "SELECT 1 FROM schema_changes WHERE name='local_source_files'").fetchone():
            continue
        if name in source_locators.ALBUM_GUARDS and conn.execute(
                "SELECT 1 FROM schema_changes WHERE name='remove_album_publication_guards'").fetchone():
            continue
        row = conn.execute("SELECT sql FROM sqlite_schema WHERE type='trigger' AND name=?", (name,)).fetchone()
        if row is None or (OLD_LOCATOR if name in source_locators.GUARDS else OLD_ALBUM) in row[0]:
            raise MigrationError(f'Source trigger still accepts legacy data: {name}')
