"""Store local compositions and recording relationships with reversible edits."""
from ..schema_contract import MigrationError
from ..schema_inspection import definitions
from yt_playlist.repos.worker_settings import save

NAME = 'recording_relationships'
REVISION = 'recording_relationship_revision'
OWNERS = ('musical_works', 'recording_relationships')
PLAYLIST_OPTION = '''allow_multiple_versions INTEGER NOT NULL DEFAULT 0
            CHECK(typeof(allow_multiple_versions)='integer' AND allow_multiple_versions IN (0,1))'''
COLUMNS = {
    'playlist_scopes': PLAYLIST_OPTION,
    'road_trip_recipes': PLAYLIST_OPTION,
    'recording_identifiers': '''work_id INTEGER REFERENCES musical_works(id)
        CHECK(work_id IS NULL OR entity_type='work')''',
    'track_sources': '''mix_context TEXT
        CHECK(mix_context IN ('mixed','unmixed'))''',
}


def predecessor_statements(statements):
    for sql in statements:
        _, kind, name, *_ = sql.split(maxsplit=3)
        if kind == 'TABLE' and (column := COLUMNS.get(name.strip('"'))):
            yield sql.replace(', ' + column, '', 1)


def install(conn, _context):
    conn.execute('''CREATE TABLE musical_works (
        id INTEGER PRIMARY KEY,
        title TEXT NOT NULL CHECK(length(trim(title)) > 0)
    )''')
    conn.execute('''CREATE TABLE recording_relationships (
        id INTEGER PRIMARY KEY,
        recording_id INTEGER NOT NULL REFERENCES recordings(id),
        kind TEXT NOT NULL,
        work_id INTEGER REFERENCES musical_works(id),
        related_recording_id INTEGER REFERENCES recordings(id),
        version_group_id TEXT CHECK(length(trim(version_group_id)) > 0),
        status TEXT NOT NULL CHECK(status IN ('candidate','accepted','rejected','withdrawn')),
        source TEXT NOT NULL CHECK(length(trim(source)) > 0),
        evidence TEXT NOT NULL CHECK(json_type(evidence) = 'object'),
        matcher_version TEXT,
        observed_at REAL NOT NULL,
        change_id TEXT NOT NULL CHECK(length(trim(change_id)) > 0),
        previous_id INTEGER UNIQUE REFERENCES recording_relationships(id),
        CHECK(related_recording_id IS NULL OR related_recording_id <> recording_id),
        CHECK((work_id IS NOT NULL) + (related_recording_id IS NOT NULL) +
              (version_group_id IS NOT NULL) = 1),
        CHECK(
            (kind IN ('performance_of','component_of') AND work_id IS NOT NULL) OR
            (kind = 'version_group' AND version_group_id IS NOT NULL) OR
            (kind IN ('live_of','remix_of','edit_of','alternate_take_of','cover_of')
                AND related_recording_id IS NOT NULL) OR
            (kind IN ('samples','references') AND version_group_id IS NULL)
        )
    )''')
    for target in ('work_id', 'related_recording_id', 'version_group_id'):
        conn.execute(f'''CREATE UNIQUE INDEX uq_recording_relationship_{target}
            ON recording_relationships(recording_id,kind,{target})
            WHERE previous_id IS NULL AND {target} IS NOT NULL''')
    conn.execute('''CREATE INDEX ix_recording_relationship_subject
        ON recording_relationships(recording_id,kind,id)''')
    conn.execute('''CREATE INDEX ix_recording_relationship_related
        ON recording_relationships(related_recording_id,id) WHERE related_recording_id IS NOT NULL''')
    conn.execute('''CREATE INDEX ix_recording_relationship_group
        ON recording_relationships(version_group_id,recording_id,id) WHERE kind='version_group' ''')
    conn.execute('''CREATE INDEX ix_recording_relationship_change ON recording_relationships(change_id)''')
    conn.execute('''CREATE TRIGGER recording_relationship_revision_subject
        BEFORE INSERT ON recording_relationships
        WHEN NEW.previous_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM recording_relationships p WHERE p.id=NEW.previous_id
              AND p.recording_id=NEW.recording_id AND p.kind=NEW.kind
              AND p.work_id IS NEW.work_id AND p.related_recording_id IS NEW.related_recording_id
              AND p.version_group_id IS NEW.version_group_id
        ) BEGIN SELECT RAISE(ABORT,'Relationship revision changed its subject'); END''')
    for owner, column in COLUMNS.items():
        conn.execute(f'ALTER TABLE {owner} ADD COLUMN {column}')
    save(conn, REVISION, '0')


def validate(conn):
    if set(definitions(conn, OWNERS)) != set(OWNERS):
        raise MigrationError('Recording relationship storage is missing')
