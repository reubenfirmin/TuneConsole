"""Remove the unused legacy '[]' AS candidates column from enrichment_conflict."""
import re

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import metadata_runtime
from yt_playlist.repos.schema_inspection import definitions

NAME = 'retire_enrichment_conflict_candidates_placeholder'
_OBJECT = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|TRIGGER|INDEX) ["`]?([^\s("`]+)')

ENRICHMENT_CONFLICT_SQL = metadata_runtime.views(entry_owner='track_sources')['enrichment_conflict']
LEGACY_ENRICHMENT_CONFLICT_SQL = (
    'CREATE VIEW enrichment_conflict AS SELECT c.runtime_id AS id,e.id AS track_id,'
    "CASE c.field WHEN 'mb_year' THEN 'year' ELSE c.field END AS field,'[]' AS candidates,"
    "CASE c.status WHEN 'user_resolved' THEN 1 WHEN 'provider_converged' THEN 2 ELSE 0 END AS resolved,"
    'NULL AS resolved_value,c.updated_at,e.recording_id,e.video_id AS input_video_id,'
    "CASE WHEN c.recording_id IS NOT NULL THEN 'recording' ELSE 'item' END AS field_scope "
    'FROM metadata_conflicts c JOIN track_sources e ON e.id=c.entry_id OR e.recording_id=c.recording_id '
    'WHERE c.runtime_id IS NOT NULL'
)


def predecessor(statements):
    """Restore the pre-C385 enrichment_conflict view containing '[]' AS candidates."""
    result = []
    for sql in statements:
        match = _OBJECT.match(sql)
        if match and match.group(1) == 'enrichment_conflict':
            result.append(LEGACY_ENRICHMENT_CONFLICT_SQL)
        else:
            result.append(sql)
    return tuple(result)


def install(conn, _context):
    conn.execute('DROP VIEW IF EXISTS enrichment_conflict')
    conn.execute(ENRICHMENT_CONFLICT_SQL)


def validate(conn):
    installed = definitions(conn, ('enrichment_conflict',))
    if 'enrichment_conflict' not in installed:
        raise MigrationError('enrichment_conflict view is missing')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(enrichment_conflict)')}
    if 'candidates' in columns:
        raise MigrationError('Legacy candidates placeholder column still exists on enrichment_conflict')
