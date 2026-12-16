"""Move complete recipe selections and ordered draft snapshots to files."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import RECIPES
from .drop_dead_schema_columns import _rewrite_table_sql

NAME = 'recipe_selection_files'
FACETS = "recipe_facets TEXT CHECK((recipe_revision IS NULL AND recipe_facets IS NULL)\n        OR (recipe_revision IS NOT NULL AND json_type(recipe_facets) IS 'array'))"
SELECTIONS = "selections TEXT NOT NULL DEFAULT\n        '{\"artists\":[],\"genres\":[]}' CHECK(json_type(selections) IS 'object'\n        AND json_type(selections,'$.artists') IS 'array' AND json_type(selections,'$.genres') IS 'array')"
DRAFT_CHECK = """CHECK(
        (draft_id IS NULL AND draft_account_id IS NULL AND draft_revision IS NULL
         AND draft_state IS NULL AND draft_updated_at IS NULL AND recovery_filename IS NULL
         AND recovery_digest IS NULL AND recovery_bytes IS NULL AND draft_selections IS NULL)
        OR
        (draft_id IS NOT NULL AND draft_revision IS NOT NULL AND draft_state IS NOT NULL
         AND draft_updated_at IS NOT NULL AND recovery_filename IS NOT NULL AND recovery_digest IS NOT NULL
         AND recovery_bytes IS NOT NULL AND draft_selections IS NOT NULL AND json_type(draft_selections)='array')
    )"""
HEADER_CHECK = DRAFT_CHECK.replace(' AND draft_selections IS NULL', '').replace(
    " AND draft_selections IS NOT NULL AND json_type(draft_selections)='array'", '')
REVISION = 'draft_revision TEXT CHECK(length(draft_revision)>0)'


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith('CREATE TABLE playlist_scopes ('):
            start = sql.index('(') + 1
            sql = sql[:start] + FACETS + ',' + sql[start:]
        elif sql.startswith('CREATE TABLE road_trip_recipes ('):
            sql = sql.replace(REVISION + ' ' + HEADER_CHECK, REVISION)
            start = sql.index('(') + 1
            sql = sql[:start] + SELECTIONS + ', draft_selections TEXT ' + DRAFT_CHECK + ',' + sql[start:]
        result.append(sql)
    return tuple(result)


def install(conn, _context):
    for scope, raw in list(conn.execute('SELECT id,recipe_facets FROM playlist_scopes WHERE recipe_facets IS NOT NULL')):
        _publish(conn, f'facets:{scope}', json.loads(raw))
    for identity, selections, draft in list(conn.execute('SELECT id,selections,draft_selections FROM road_trip_recipes')):
        _publish(conn, f'road-trip:{identity}', json.loads(selections))
        if draft is not None:
            _publish(conn, f'draft:{identity}', json.loads(draft))
    conn.execute('ALTER TABLE playlist_scopes DROP COLUMN recipe_facets')
    _rewrite_table_sql(conn, 'road_trip_recipes', (
        ('draft_selections TEXT ' + DRAFT_CHECK, 'draft_selections TEXT'),
        (REVISION, REVISION + ' ' + HEADER_CHECK)))
    conn.execute('ALTER TABLE road_trip_recipes DROP COLUMN selections')
    conn.execute('ALTER TABLE road_trip_recipes DROP COLUMN draft_selections')


def _publish(conn, name, value):
    RECIPES.write(conn, name, value)
    if RECIPES.read(conn, name) != value:
        raise MigrationError('Recipe selection conversion was incomplete')


def validate(conn):
    for table, columns in (('playlist_scopes', {'recipe_facets'}), ('road_trip_recipes', {'selections', 'draft_selections'})):
        if columns & {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}:
            raise MigrationError('Recipe selections remain in SQLite')
