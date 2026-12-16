"""Move recommendation publication and retirement checks to repositories."""
from .. import destination_schema
from ..schema_contract import MigrationError
from . import simplify_recommendation_publication

NAME = 'remove_recommendation_publication_guards'
NAMES = (
    'admit_recommendation_chunk_receipt_insert', 'admit_recommendation_chunk_receipt_update',
    'clicked_pool_install', 'complete_recommendation_generation', 'complete_recommendation_pool',
    'complete_recommendation_pool_selection', 'frozen_recommendation_candidates_delete',
    'frozen_recommendation_candidates_insert', 'frozen_recommendation_candidates_update',
    'frozen_recommendation_chunk_receipt_delete', 'frozen_recommendation_chunk_receipt_update',
    'frozen_recommendation_framing', 'frozen_recommendation_generation_surfaces_delete',
    'frozen_recommendation_generation_surfaces_insert', 'frozen_recommendation_generation_surfaces_update',
    'frozen_recommendation_surface_pools_delete', 'frozen_recommendation_surface_pools_insert',
    'frozen_recommendation_surface_pools_update', 'guard_home_recommendation_retirement',
    'immutable_recommendation_generation', 'immutable_recommendation_pool',
    'immutable_recommendation_pool_selection', 'new_recommendation_generation', 'new_recommendation_pool',
    'published_recommendation_surface_insert', 'published_recommendation_surface_update',
    'recommendation_candidate_radio_insert', 'recommendation_candidate_radio_update',
    'recommendation_generation_transition', 'retained_recommendation_chunk_surface_delete',
    'retained_recommendation_chunk_surface_update', 'retained_recommendation_generation',
    'retained_recommendation_generation_delete', 'retained_recommendation_pool',
)


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    definitions.update(simplify_recommendation_publication.NEW_TRIGGERS)
    definitions['immutable_recommendation_generation'] = (
        'CREATE TRIGGER immutable_recommendation_generation BEFORE UPDATE OF '
        'id,external_key,output_digest,bundle_required,input_revision,revision_reason,created_at '
        "ON recommendation_generations BEGIN SELECT RAISE(ABORT,'Recommendation generation inputs are immutable'); END")
    definitions['immutable_recommendation_pool'] = (
        'CREATE TRIGGER immutable_recommendation_pool BEFORE UPDATE OF '
        'id,pool_key,input_fingerprint,content_digest,purpose,eligible_count ON recommendation_pools '
        "BEGIN SELECT RAISE(ABORT,'Recommendation pool content is immutable'); END")
    definitions['complete_recommendation_pool_selection'] = (
        'CREATE TRIGGER complete_recommendation_pool_selection BEFORE INSERT ON recommendation_surface_pools '
        'WHEN NOT EXISTS(SELECT 1 FROM recommendation_pools p JOIN recommendation_generations g '
        'ON g.id=NEW.generation_id WHERE p.id=NEW.pool_id AND p.complete=1 AND p.retiring=0) '
        "BEGIN SELECT RAISE(ABORT,'Recommendation pool is incomplete or retiring'); END")
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete recommendation publication trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit recommendation publication triggers remain')
