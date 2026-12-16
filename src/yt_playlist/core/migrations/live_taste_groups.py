"""Replace published musical group snapshots with one current flat partition.

The old packed definition is read once during upgrade. Ordinary group reads and
grooming use the current description and membership rows after this change.
"""
import json

from yt_playlist.repos.catalog_query import LIBRARY_RECORDINGS_SQL
from . import legacy_group_documents
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions


NAME = 'live_flat_taste_groups'
MEMBERS = '''CREATE TABLE group_members (
    recording_id INTEGER PRIMARY KEY REFERENCES recordings(id),
    group_id INTEGER REFERENCES taste_groups(id),
    groomed_input_digest BLOB CHECK(groomed_input_digest IS NULL OR length(groomed_input_digest)=32),
    exploration_cursor INTEGER NOT NULL DEFAULT 0 CHECK(exploration_cursor>=0)
)'''
GROUP_INDEX = 'CREATE INDEX ix_group_members_group ON group_members(group_id,recording_id) WHERE group_id IS NOT NULL'
IMMUTABLE_RECOMMENDATION = ('''CREATE TRIGGER immutable_recommendation_generation
    BEFORE UPDATE OF id,external_key,policy_version,output_digest,bundle_required,
                     input_revision,revision_reason,created_at ON recommendation_generations
    BEGIN SELECT RAISE(ABORT,'Recommendation generation inputs are immutable'); END''')

# These safeguards describe the superseded immutable publication, its staged
# checkpoint, and historical roots. Saved offers and listening facts stay in
# their own stores; they do not need the old publication tables to survive.
OLD_TRIGGERS = (
    'complete_group_publication', 'group_evidence_setting_delete_holds',
    'group_evidence_setting_insert', 'group_evidence_setting_insert_holds',
    'home_retains_group_generation', 'home_retains_group_version',
    'immutable_group_generation', 'immutable_group_members', 'immutable_group_versions',
    'new_group_generation_is_unpublished',
    'published_group_parent_group_generations_insert',
    'published_group_parent_group_generations_update',
    'published_group_parent_recommendation_generations_insert',
    'published_group_parent_recommendation_generations_update',
    'retained_group_checkpoint_publication_delete', 'retained_group_generation_delete',
    'retained_group_generations_evidence_delete', 'retained_group_generations_evidence_update',
    'retained_group_publication_update', 'retained_group_versions_evidence_delete',
    'retained_group_versions_evidence_update', 'retained_group_worker_checkpoint_delete',
    'retained_recommendation_group', 'sealed_group_members_delete',
    'sealed_group_members_insert', 'sealed_group_version_update',
    'staged_group_version_insert',
)


def _current_definitions(conn):
    return list(conn.execute('''SELECT v.group_id,v.definition_filename,v.definition_digest,
        v.definition_bytes,v.definition_offset
        FROM group_versions v JOIN group_generations g ON g.id=v.generation_id
        WHERE g.is_active=1 AND v.leaf=1 AND v.position IS NOT NULL AND v.legacy=0
        ORDER BY v.group_id'''))


def install(conn, _context):
    current = _current_definitions(conn)
    if len({row[0] for row in current}) != len(current):
        raise MigrationError('One active musical group has multiple current definitions')
    duplicate = conn.execute('''SELECT m.recording_id FROM group_members m
        JOIN group_versions v ON v.id=m.group_version_id
        JOIN group_generations g ON g.id=v.generation_id
        WHERE g.is_active=1 AND v.leaf=1 AND m.recording_id IS NOT NULL
        GROUP BY m.recording_id HAVING count(DISTINCT v.group_id)>1 LIMIT 1''').fetchone()
    if duplicate:
        raise MigrationError('One recording belongs to multiple current musical groups')

    conn.execute("ALTER TABLE taste_groups ADD COLUMN current_definition TEXT "
                 "CHECK(current_definition IS NULL OR json_type(current_definition)='object')")
    for group_id, filename, digest, size, offset in current:
        definition = legacy_group_documents.read(filename, digest, size, offset, 'definition')
        if not isinstance(definition.get('name'), str) or not definition['name']:
            raise MigrationError('Current musical group has no display name')
        # Hierarchy and policy details belonged to the old publication. Keep
        # only the description users see; size is counted from live membership.
        description = {key: definition[key] for key in
                       ('base', 'display', 'families', 'genres', 'medians',
                        'name', 'rep_keys', 'subtitle', 'traits') if key in definition}
        conn.execute('UPDATE taste_groups SET current_definition=? WHERE id=?',
                     (json.dumps(description, separators=(',', ':'), ensure_ascii=False), group_id))

    for trigger in OLD_TRIGGERS:
        conn.execute(f'DROP TRIGGER IF EXISTS {trigger}')
    conn.execute('DROP TRIGGER immutable_recommendation_generation')
    conn.execute('DROP INDEX ix_recommendation_generation_group')
    conn.execute('ALTER TABLE group_members RENAME TO old_group_members')
    conn.execute(MEMBERS)
    conn.execute(GROUP_INDEX)
    # Start every scoped recording with a cursor, even if initial evidence was
    # insufficient to assign a group. Enrichment can then bring gaps into the
    # same bounded grooming sweep as already grouped recordings.
    conn.execute(f'INSERT INTO group_members(recording_id) SELECT recording_id FROM ({LIBRARY_RECORDINGS_SQL})')
    conn.execute('''UPDATE group_members SET group_id=(
        SELECT v.group_id FROM old_group_members m
        JOIN group_versions v ON v.id=m.group_version_id
        JOIN group_generations g ON g.id=v.generation_id
        WHERE m.recording_id=group_members.recording_id AND g.is_active=1
              AND v.leaf=1 AND v.position IS NOT NULL AND v.legacy=0 LIMIT 1)''')
    conn.execute('UPDATE recommendation_generations SET group_generation_id=NULL '
                 'WHERE group_generation_id IS NOT NULL')
    conn.execute('ALTER TABLE recommendation_generations DROP COLUMN group_generation_id')
    conn.execute(IMMUTABLE_RECOMMENDATION)
    # Keep identities with any old definition, including historical ones that
    # saved offers may name. Dropping the superseded child table before deleting
    # unused identities also avoids SQLite checking all 10k child rows for each
    # of roughly 80k removed parents through a non-leading FK index.
    referenced_group_ids = sorted({row[0] for row in conn.execute(
        'SELECT group_id FROM group_versions WHERE group_id IS NOT NULL')})
    conn.execute('DROP TABLE old_group_members')
    conn.execute('DROP TABLE group_versions')
    conn.execute('DROP TABLE group_generations')
    placeholders = ','.join('?' for _ in referenced_group_ids)
    conn.execute(f'''DELETE FROM taste_groups WHERE legacy_mode_id IS NULL
        AND id NOT IN ({placeholders})''', referenced_group_ids)
    # Root rows protected only superseded packed group snapshots. Their
    # originating offers, responses, and manifests retain captured content.
    conn.execute("DELETE FROM settings WHERE key GLOB 'musical_group_evidence:*'")
    conn.execute("DELETE FROM settings WHERE key IN ("
                 "'rec_group_shadow_progress','rec_group_shadow_checkpoint',"
                 "'group_unresolved_checkpoint','group_fit_fingerprint',"
                 "'group_retention_roots_complete')")


def validate(conn):
    owners = ('taste_groups', 'group_members', 'ix_group_members_group')
    if set(definitions(conn, owners)) != set(owners):
        raise MigrationError('Current musical group storage is incomplete')
    if any(conn.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (name,)).fetchone()
           for name in ('group_versions', 'group_generations', 'old_group_members')):
        raise MigrationError('Versioned musical group storage remains')
    if conn.execute('''SELECT name FROM sqlite_schema WHERE type IN ('view','trigger')
        AND (sql LIKE '%group_versions%' OR sql LIKE '%group_generations%'
             OR sql LIKE '%old_group_members%') LIMIT 1''').fetchone():
        raise MigrationError('A database object still reads versioned musical groups')
    if 'group_generation_id' in {row[1] for row in
                                 conn.execute('PRAGMA table_info(recommendation_generations)')}:
        raise MigrationError('Recommendation generations still hold a group snapshot')
    group_cols = {row[1] for row in conn.execute('PRAGMA table_info(taste_groups)')}
    defined_col = 'name' if 'name' in group_cols else 'current_definition'
    if conn.execute(f'SELECT 1 FROM group_members m JOIN taste_groups g ON g.id=m.group_id '
                    f'WHERE m.group_id IS NOT NULL AND g.{defined_col} IS NULL LIMIT 1').fetchone():
        raise MigrationError('Current membership has no current group description')
