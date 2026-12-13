"""Allow local listens to use the existing canonical playlist reference."""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions
from .browser_listening_duration import OWNER as PREVIOUS_OWNER

NAME = 'local_listening_playlist'
OWNER = PREVIOUS_OWNER.replace(' AND membership_ref_id IS NULL', '')
PREVIOUS_BACKUP_OWNER = ('AND playlist_account_id IS NOT NULL AND playlist_provider_id IS NOT NULL\n'
                         '                AND length(playlist_provider_id)>0 AND playlist_captured_at IS NOT NULL')
BACKUP_OWNER = ('AND (playlist_id IS NOT NULL OR (playlist_account_id IS NOT NULL '
                'AND playlist_provider_id IS NOT NULL AND length(playlist_provider_id)>0)) '
                'AND playlist_captured_at IS NOT NULL')
TRIGGERS = ('play_event_membership_insert', 'play_event_membership_update')
PREVIOUS_MEMBERSHIP = 'WHEN NEW.membership_ref_id IS NOT NULL AND NOT EXISTS'
MEMBERSHIP = 'WHEN NEW.membership_ref_id IS NOT NULL AND NEW.local_capture_id IS NULL AND NOT EXISTS'


def install(conn, _context):
    sql = definitions(conn, ('play_events',))['play_events']
    backups = definitions(conn, ('collection_file_writes',))['collection_file_writes']
    if PREVIOUS_OWNER not in sql:
        raise MigrationError('Unexpected local listening owner constraint')
    if PREVIOUS_BACKUP_OWNER not in backups:
        raise MigrationError('Unexpected playlist backup owner constraint')
    # Only relax the ownership check. Keep event IDs, references and indexes;
    # there is no event copy or bulk conversion on startup.
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute("UPDATE main.sqlite_schema SET sql=? WHERE type='table' AND name='play_events'",
                     (sql.replace(PREVIOUS_OWNER, OWNER, 1),))
        conn.execute("UPDATE main.sqlite_schema SET sql=? WHERE type='table' AND name='collection_file_writes'",
                     (backups.replace(PREVIOUS_BACKUP_OWNER, BACKUP_OWNER, 1),))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')
    for name, trigger in definitions(conn, TRIGGERS).items():
        if PREVIOUS_MEMBERSHIP not in trigger:
            raise MigrationError('Unexpected playlist listening trigger: ' + name)
        conn.execute(f'DROP TRIGGER {name}')
        conn.execute(trigger.replace(PREVIOUS_MEMBERSHIP, MEMBERSHIP, 1))


def validate(conn):
    installed = definitions(conn, ('play_events', 'collection_file_writes'))
    if OWNER not in installed.get('play_events', ''):
        raise MigrationError('Local listening playlist reference is unavailable')
    if BACKUP_OWNER not in installed.get('collection_file_writes', ''):
        raise MigrationError('Local playlist backup ownership is unavailable')
    if conn.execute("SELECT 1 FROM schema_changes WHERE name='remove_domain_integrity_guards'").fetchone():
        return
    triggers = definitions(conn, TRIGGERS)
    if any(MEMBERSHIP not in triggers.get(name, '') for name in TRIGGERS):
        raise MigrationError('Local playlist listening trigger is unavailable')
