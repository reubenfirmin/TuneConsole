"""Give playable sources an explicit storage kind and registered file locator.

This change adds storage only. The later local-source cutover imports the
old registry and retires the temporary null-kind guards.
"""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions


NAME = 'source_storage_kind_and_locator'
COLUMNS = (
    "source_type TEXT CHECK(source_type IN ('youtube','local','unresolved'))",
    'local_id TEXT',
    'local_root TEXT',
    'local_path TEXT',
    "local_revision TEXT CHECK(local_revision IS NULL OR json_type(local_revision)='array')",
    "local_details TEXT CHECK(local_details IS NULL OR json_type(local_details)='object')",
    'local_present INTEGER NOT NULL DEFAULT 1 CHECK(local_present IN (0,1))',
)
INDEX = 'ix_track_source_local_id'
GUARDS = ('track_source_locator_insert', 'track_source_locator_update')
ALBUM_GUARDS = ('album_source_agreement_insert', 'album_source_agreement_update')


def install(conn, _context):
    for column in COLUMNS:
        conn.execute('ALTER TABLE track_sources ADD COLUMN ' + column)
    conn.execute(f"CREATE UNIQUE INDEX {INDEX} ON track_sources(local_id) WHERE source_type='local'")
    invalid = """NEW.source_type IS NOT NULL AND NOT COALESCE((
        (NEW.source_type='youtube' AND NEW.video_id IS NOT NULL AND NEW.local_id IS NULL
            AND NEW.local_root IS NULL AND NEW.local_path IS NULL) OR
        (NEW.source_type='local' AND NEW.video_id IS NULL AND length(NEW.local_id)>0
            AND length(NEW.local_root)>0 AND length(NEW.local_path)>0
            AND NEW.local_revision IS NOT NULL AND NEW.local_details IS NOT NULL) OR
        (NEW.source_type='unresolved' AND NEW.video_id IS NULL AND NEW.local_id IS NULL
            AND NEW.local_root IS NULL AND NEW.local_path IS NULL)),0)"""
    for name, event in zip(GUARDS, ('INSERT', 'UPDATE OF source_type,video_id,local_id,local_root,local_path,local_revision,local_details')):
        conn.execute(f"CREATE TRIGGER {name} BEFORE {event} ON track_sources WHEN {invalid} "
                     "BEGIN SELECT RAISE(ABORT,'Invalid source locator'); END")
    for name, event in zip(ALBUM_GUARDS, ('INSERT', 'UPDATE')):
        conn.execute(f'DROP TRIGGER {name}')
        conn.execute(f'''CREATE TRIGGER {name} BEFORE {event} ON album_occurrence_sources
            WHEN NOT EXISTS(SELECT 1 FROM album_track_occurrences o JOIN track_sources s ON s.id=NEW.entry_id
                WHERE o.id=NEW.occurrence_id AND o.recording_id=s.recording_id
                  AND NEW.provider=COALESCE(s.source_type,CASE WHEN s.video_id IS NOT NULL
                      THEN 'youtube' ELSE 'unresolved' END))
            BEGIN SELECT RAISE(ABORT,'Album occurrence source disagrees with its subject or provider'); END''')


def validate(conn):
    retired = conn.execute("SELECT 1 FROM schema_changes WHERE name='local_source_files'").fetchone()
    expected = (INDEX,) if retired else (INDEX, *GUARDS)
    if set(definitions(conn, expected)) != set(expected):
        raise MigrationError('Source locator storage is missing')
