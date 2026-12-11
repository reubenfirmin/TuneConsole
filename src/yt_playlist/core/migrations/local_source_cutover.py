"""Finish the installed local registry conversion before normal reads resume."""
import json

from ..schema_contract import MigrationError
from yt_playlist.repos import artist_catalog, local_sources, worker_settings
from . import source_locators


NAME = 'retire_local_source_registry'
REGISTRY_KEY = 'local_music_preview'
PREPARATION_KEY = 'local_source_preparation'
PREFIX = 'local-audio:'
OLD_LOCATOR = 'NEW.source_type IS NOT NULL AND NOT COALESCE(('
NEW_LOCATOR = 'NOT COALESCE(('
OLD_ALBUM = "NEW.provider=COALESCE(s.source_type,CASE WHEN s.video_id IS NOT NULL\n                      THEN 'youtube' ELSE 'unresolved' END)"
NEW_ALBUM = 'NEW.provider=s.source_type'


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
        values = local_sources._stored_file(identity, row, present=identity in files)
        conn.execute("UPDATE track_sources SET source_type='local',source_ref=NULL," +
                     ','.join(column + '=?' for column in values) + ' WHERE id=?',
                     (*values.values(), source['id']))
    if pending:
        config = {key: value for key, value in legacy.items() if key not in ('files', 'missing_files')}
        config.update(json.loads(worker_settings.read(conn, local_sources.CONFIG_KEY) or '{}'))
        worker_settings.save(conn, local_sources.CONFIG_KEY, json.dumps(config))
        snapshot = local_sources.load(conn, context.now)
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
            credits = local_sources.publish(conn, snapshot, context.now)
            for entry, artist, members, source in credits:
                artist_catalog.observe(conn, entry, artist, members, source=source, now=context.now)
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
        row = conn.execute("SELECT sql FROM sqlite_schema WHERE type='trigger' AND name=?", (name,)).fetchone()
        if row is None or (OLD_LOCATOR if name in source_locators.GUARDS else OLD_ALBUM) in row[0]:
            raise MigrationError(f'Source trigger still accepts legacy data: {name}')
