"""Compiled release-baseline schema and current structural validation."""
from collections import Counter, defaultdict
from contextlib import closing
from contextvars import ContextVar
from functools import lru_cache
from yt_playlist.core import sqlite as sqlite3

from .. import destination_schema
from ..schema_contract import MigrationError, table_clauses, tokens as _tokens


VERSION = 107
DEFINITIONS = (destination_schema.RELEASE_DEFINITION, destination_schema.DEFINITION)
SEED_SETTINGS = {}
_LEGACY_SEED_SETTINGS = {
    'catalog_identity_version': '2',
    'discovery_enrichment_audit_requeued': '1',
    'enrich_ts_backfilled': '1',
    'enrich_unattempted_batch_repaired': '1',
    'like_ratchet_repaired': 'adjusted 0 of 0 like-touched axis weight(s); 0 like row(s) stamped '
                            'sync-provenance; 0 once-ever graduation stamp(s) backfilled',
    'playlist_created_at_backfilled': '1',
}


def _checks(sql):
    return _check_tokens(_tokens(sql))


def _check_tokens(tokens):
    checks = []
    for start, token in enumerate(tokens[:-1]):
        if token != 'check' or tokens[start + 1] != '(':
            continue
        depth = 0
        for end in range(start + 1, len(tokens)):
            depth += (tokens[end] == '(') - (tokens[end] == ')')
            if depth == 0:
                checks.append(tokens[start + 2:end])
                break
    return Counter(checks)


def _foreign_key_deferrals(tokens):
    """SQLite's FK pragma omits deferral; retain it on its actual owning key."""
    result = Counter()
    for clause in table_clauses(tokens):
        depth = 0
        top_level = []
        for position, token in enumerate(clause):
            if depth == 0:
                top_level.append(position)
            depth += (token == '(') - (token == ')')
        reference = next((p for p in top_level if clause[p] == 'references'), None)
        if reference is None:
            continue
        declaration = clause[2:] if clause[0] == 'constraint' else clause
        if declaration[:2] == ('foreign', 'key'):
            children = tuple(t for t in declaration[3:declaration.index(')')] if t != ',')
        else:
            children = (clause[0],)
        parent = clause[reference + 1]
        parent_columns = ()
        if clause[reference + 2:reference + 3] == ('(',):
            end = clause.index(')', reference + 3)
            parent_columns = tuple(t for t in clause[reference + 3:end] if t != ',')
        deferral = ()
        for position in top_level:
            if position > reference and clause[position] == 'deferrable':
                start = position - (clause[position - 1] == 'not')
                end = position + (3 if clause[position + 1:position + 2] == ('initially',) else 1)
                deferral = clause[start:end]
        result[(children, parent, parent_columns, deferral)] += 1
    return result


def _table(conn, name, sql):
    from yt_playlist.repos import schema_inspection
    return schema_inspection.table(conn, name, sql, lambda: _inspect_table(conn, name, sql))


@lru_cache(maxsize=1024)
def _table_declarations(sql):
    """Immutable facts from exact DDL, independent of live SQLite observations."""
    tokens = _tokens(sql)
    # table_list resolves columns of every main/TEMP view, even when its name
    # argument or WHERE clause names one table. Repeating that work per owner
    # makes admission expand unrelated nested publication views hundreds of
    # times. SQLite has already validated this stored CREATE TABLE statement;
    # its trailing options contain exactly these two flags. Column names,
    # defaults and CHECK expressions occur before the final closing parenthesis.
    end = max((index for index, token in enumerate(tokens) if token == ')'), default=-1)
    options = tokens[end+1:] if end>=0 else ()
    flags = (int(any(options[index:index+2] == ('without', 'rowid') for index in range(len(options)-1))),
             int('strict' in options))
    annotations = Counter()
    for position, token in enumerate(tokens):
        if token == 'collate':
            annotations[tokens[position:position + 2]] += 1
        elif token == 'autoincrement':
            annotations[(token,)] += 1
    return (tuple(_check_tokens(tokens).items()), flags, tuple(annotations.items()),
            tuple(_foreign_key_deferrals(tokens).items()))


def _inspect_table(conn, name, sql):
    quoted = '"' + name.replace('"', '""') + '"'
    # Structure observations are bounded by the declared schema. Fetch each
    # result once rather than crossing the instrumented DB handle per column,
    # key and index during every migration's admission check.
    columns = {r[1]: (r[2].upper(), r[3], r[4], r[5], r[6])
               for r in conn.execute(f'PRAGMA main.table_xinfo({quoted})').fetchall()}
    grouped_keys = defaultdict(list)
    for row in conn.execute(f'PRAGMA main.foreign_key_list({quoted})').fetchall():
        grouped_keys[row[0]].append(row)
    foreign_keys = Counter(tuple(tuple(r[2:]) for r in sorted(rows, key=lambda r: r[1]))
                           for rows in grouped_keys.values())
    unique = Counter()
    for index in conn.execute(f'PRAGMA main.index_list({quoted})').fetchall():
        if index[3] in ('u', 'pk'):
            index_name = '"' + index[1].replace('"', '""') + '"'
            unique[(index[3], tuple((r[2], r[3], r[4]) for r in conn.execute(
                f'PRAGMA main.index_xinfo({index_name})').fetchall() if r[5]))] += 1
    checks, flags, annotations, deferrals = _table_declarations(sql)
    # All counts come from observed declarations and are strictly positive.
    # Plain mappings preserve multiplicity and compare/copy directly; Counter's
    # missing/zero normalization adds work to every unchanged-table admission.
    return (columns, dict(foreign_keys), dict(unique), dict(checks), flags,
            dict(annotations), dict(deferrals))


def _schema_contract(statements):
    return _copy_contract(_reference_contract(tuple(statements)))


def _copy_contract(observations):
    from yt_playlist.repos.schema_inspection import _copy_table

    # Only reference DDL is cached. Every caller receives its own mappings;
    # adjusting a predecessor's accepted owners cannot change another contract.
    return {name: (kind, _copy_table(value) if kind == 'table' else value)
            for name, (kind, value) in observations.items()}


_REFERENCE_CONNECTION = ContextVar('schema_reference_connection', default=None)


@lru_cache(maxsize=16)
def _reference_contract(statements):
    """Private reference observations, keyed by the complete ordered SQL."""
    return _build_reference_contract(statements)


def _build_reference_contract(statements):
    if not statements:
        return {}
    reference = sqlite3.connect(':memory:')
    token = _REFERENCE_CONNECTION.set(reference)
    try:
        # This private reference is discarded after its observations are read.
        # Build all of its DDL in one transaction instead of committing SQLite's
        # schema bookkeeping after every individual table, index and trigger.
        reference.execute('BEGIN')
        for sql in statements:
            reference.execute(sql)
        return {
            name: (kind, _reference_table(name, sql) if kind == 'table' else _tokens(sql))
            for name, kind, sql in reference.execute(
                "SELECT name,type,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'").fetchall()
        }
    finally:
        _REFERENCE_CONNECTION.reset(token)
        reference.close()


@lru_cache(maxsize=1024)
def _reference_table(name, sql):
    """An unchanged reference table has the same declared constraints in every layout.

    Only shipped CREATE TABLE text is reused here. Observe the private contract
    database already built by the caller, rather than constructing another
    database for every table. The cache retains values, never connections.
    Live observations still belong to their connection's admission session.
    """
    if (reference := _REFERENCE_CONNECTION.get()) is not None:
        return _inspect_table(reference, name, sql)
    with closing(sqlite3.connect(':memory:')) as reference:
        reference.execute(sql)
        return _inspect_table(reference, name, sql)


def _applied_changes(conn):
    """Read installed change names after checking the shipped history prefix."""
    if not conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='schema_changes'").fetchone():
        return set()
    rows = [list(row) for row in conn.execute('SELECT version,name FROM schema_changes ORDER BY version')]
    expected = destination_schema.definition()['regular_history']
    if rows != expected[:len(rows)]:
        raise MigrationError('Regular schema history is not the supported contiguous prefix')
    return {name for _, name in rows}


@lru_cache(maxsize=1)
def _metadata_predecessor_statements():
    """Reconstruct the installed pre-retirement contract from its upgrade path.

    The shipped destination contains only current storage. Older installations
    are admitted against the actual predecessor generated by migrations 229-275.
    """
    from . import regular, schema_bootstrap
    from .runner import Context

    with closing(sqlite3.connect(':memory:')) as reference:
        reference.row_factory = sqlite3.Row
        reference.execute('PRAGMA foreign_keys=ON')
        reference.execute('BEGIN IMMEDIATE')
        schema_bootstrap.install_release(reference, 0.)
        # The reference describes the shipped predecessor, independent of the
        # selected upgrade target. A shortened runner registry must not cache
        # an incomplete contract for later admissions in the same process.
        for change in regular.POST_RELEASE_CHANGES:
            if change.version >= 276:
                break
            change.apply(reference, Context(0.))
            reference.execute('INSERT INTO schema_changes VALUES (?,?,?)',
                              (change.version, change.name, 0.))
        return tuple(sql for sql, in reference.execute(
            "SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'view' THEN 1 "
            "WHEN 'index' THEN 2 ELSE 3 END,name"))


def validate(conn, *, foreign_keys=True, data=True):
    from . import radio_command_retirement, source_metadata_checked, vibe_source_priority, vibe_version_removal
    from . import query_index_cleanup, recording_alias_index, slow_sql_indexes
    from . import artist_provider_reconciliation
    from . import provider_outcomes
    from . import radio_recording_queues, vibe_accuracy_revision, vibe_heuristic_cutover, vibe_prediction_intervals
    from . import album_description_attempts, app_playlist_scopes, current_playlists, enrichment_run_history, explicit_local_source_locator, recording_neighbor_edges, source_locators, vibe_score_storage
    from . import device_listening_storage, device_rating_storage, mix_recording_index, mixed_playlist_storage
    from . import recording_relationship_storage, rebuild_history, steering_event_storage, upload_recording_review_storage
    from . import live_taste_groups, playlist_version_option_retirement, recommendation_policy_retirement
    from . import retire_archive_evidence_view, retire_generic_proposals, source_pin_retirement
    from . import playlist_mirror_storage
    from . import enrichment_history_consolidation
    from . import action_app_mirror_target, action_history_retention, browser_listening_duration, takeout_artist_origins
    from . import local_source_cutover, playlist_occurrence_uniqueness
    from . import local_listening_playlist
    from . import consolidate_schema_triggers, drop_dead_schema_columns, optimize_schema_views
    from . import simplify_recommendation_publication, retire_legacy_modes_and_mood_events, storage_retention_and_trigger_fixes
    from . import enrichment_preference_storage, playlist_merge_dismissal_storage
    from . import provenance_cutover, retire_recommendation_counters
    from . import remove_library_update_triggers
    from . import remove_recommendation_input_triggers
    from . import remove_playlist_and_playback_refresh_triggers
    from . import remove_feedback_write_triggers
    from . import remove_artist_credit_triggers
    from . import remove_vibe_accuracy_triggers
    from . import remove_vibe_evidence_triggers, remove_vibe_link_triggers, remove_album_evidence_triggers
    from . import remove_recovery_operation_triggers
    from . import remove_recovery_reference_triggers
    from . import remove_prepared_input_triggers
    from . import remove_native_queue_triggers
    from . import remove_sample_embedding_triggers
    from . import remove_catalog_refresh_triggers, remove_source_projection_triggers, remove_album_work_triggers
    from . import remove_recommendation_publication_guards, remove_embedding_publication_guards
    from . import remove_vibe_calculation_guards, remove_served_impression_triggers, remove_classifier_retirement_triggers
    from . import remove_album_publication_guards, remove_action_recovery_guards, remove_paid_description_guards
    from . import remove_artist_credit_guards, remove_mix_choice_guards
    from . import audio_file_layout, managed_layout, metadata_file_layout, retire_credit_checkpoint, retire_vibe_labels
    from . import choice_learning_files, tv_state_files, audio_annotation_files, taste_control_files
    from . import action_inventory_files
    from . import playlist_undo_files
    from . import model_run_files
    from . import recipe_selection_files
    from . import provider_document_files, playback_document_files
    from . import clicked_selection_files
    from . import background_document_files
    from . import catalog_redirect_files
    from . import listening_event_fields
    from . import individual_rankings
    from . import content_and_exposure, local_source_files
    from . import acousticbrainz_score_columns
    from . import current_rankings
    from . import retire_vibe_intervals
    from . import remove_vibe_artist_snapshots
    from . import acousticbrainz_classifier_columns
    from . import playback_state_cutover
    from . import playlist_scope_state_cutover
    from . import remove_domain_integrity_guards
    from . import catalog_credits_and_relationships_cutover
    from . import catalog_metadata_storage_cutover
    from . import remove_remaining_schema_triggers
    from . import discovery_exposure_cutover
    from . import enrichment_results_and_musical_sources_cutover
    from . import taste_group_and_graduation_cutover
    from . import file_receipt_and_publication_cutover
    from . import optimize_listening_and_playback_queries
    from . import optimize_eligible_listening_evidence
    from . import retire_settings_json_and_runtime_state
    from . import optimize_charts_panel_indexes
    from . import retire_enrichment_conflict_candidates_placeholder
    from . import retire_orphan_settings_keys
    from . import retire_playlist_item_source_choices
    from . import pack_small_files_and_prune_history

    applied = _applied_changes(conn)
    if len(applied) < destination_schema.RELEASE_CHANGE:
        raise MigrationError('This database predates the v0.1.21 schema baseline')
    statements = (tuple(destination_schema.statements()) if 'retire_metadata_evidence' in applied
                  else _metadata_predecessor_statements())
    if 'retire_metadata_evidence' in applied:
        if pack_small_files_and_prune_history.NAME not in applied:
            statements = pack_small_files_and_prune_history.predecessor(statements)
        if retire_playlist_item_source_choices.NAME not in applied:
            statements = retire_playlist_item_source_choices.predecessor(statements)
        if retire_enrichment_conflict_candidates_placeholder.NAME not in applied:
            statements = retire_enrichment_conflict_candidates_placeholder.predecessor(statements)
        if optimize_charts_panel_indexes.NAME not in applied:
            statements = optimize_charts_panel_indexes.predecessor(statements)
        if retire_settings_json_and_runtime_state.NAME not in applied:
            statements = retire_settings_json_and_runtime_state.predecessor(statements)
        if optimize_eligible_listening_evidence.NAME not in applied:
            statements = optimize_eligible_listening_evidence.predecessor(statements)
        if optimize_listening_and_playback_queries.NAME not in applied:
            statements = optimize_listening_and_playback_queries.predecessor(statements)
        if file_receipt_and_publication_cutover.NAME not in applied:
            statements = file_receipt_and_publication_cutover.predecessor(statements)
        if taste_group_and_graduation_cutover.NAME not in applied:
            statements = taste_group_and_graduation_cutover.predecessor(statements)
        if enrichment_results_and_musical_sources_cutover.NAME not in applied:
            statements = enrichment_results_and_musical_sources_cutover.predecessor(statements)
        if discovery_exposure_cutover.NAME not in applied:
            statements = discovery_exposure_cutover.predecessor(statements)
        if remove_remaining_schema_triggers.NAME not in applied:
            statements = remove_remaining_schema_triggers.predecessor(statements)
        if catalog_metadata_storage_cutover.NAME not in applied:
            statements = catalog_metadata_storage_cutover.predecessor(statements)
        if catalog_credits_and_relationships_cutover.NAME not in applied:
            statements = catalog_credits_and_relationships_cutover.predecessor(statements)
        if remove_domain_integrity_guards.NAME not in applied:
            statements = remove_domain_integrity_guards.predecessor(statements)
        if playlist_scope_state_cutover.NAME not in applied:
            statements = playlist_scope_state_cutover.predecessor(statements)
        if playback_state_cutover.NAME not in applied:
            statements = playback_state_cutover.predecessor(statements)
        if acousticbrainz_classifier_columns.NAME not in applied:
            statements = acousticbrainz_classifier_columns.predecessor(statements)
        if remove_vibe_artist_snapshots.NAME not in applied:
            statements = remove_vibe_artist_snapshots.predecessor(statements)
        if retire_vibe_intervals.NAME not in applied:
            statements = retire_vibe_intervals.predecessor(statements)
        if current_rankings.NAME not in applied:
            statements = current_rankings.predecessor(statements)
        if acousticbrainz_score_columns.NAME not in applied:
            statements = acousticbrainz_score_columns.predecessor(statements)
        if content_and_exposure.NAME not in applied:
            statements = content_and_exposure.predecessor(statements)
        if local_source_files.NAME not in applied:
            statements = local_source_files.predecessor(statements)
        if individual_rankings.NAME not in applied:
            statements = individual_rankings.predecessor(statements)
        if listening_event_fields.NAME not in applied:
            statements = listening_event_fields.predecessor(statements)
        if catalog_redirect_files.NAME not in applied:
            statements = catalog_redirect_files.predecessor(statements)
        if background_document_files.NAME not in applied:
            statements = background_document_files.predecessor(statements)
        if clicked_selection_files.NAME not in applied:
            statements = clicked_selection_files.predecessor(statements)
        if playback_document_files.NAME not in applied:
            statements = playback_document_files.predecessor(statements)
        if provider_document_files.NAME not in applied:
            statements = provider_document_files.predecessor(statements)
        if recipe_selection_files.NAME not in applied:
            statements = recipe_selection_files.predecessor(statements)
        if model_run_files.NAME not in applied:
            statements = model_run_files.predecessor(statements)
        if playlist_undo_files.NAME not in applied:
            statements = playlist_undo_files.predecessor(statements)
        if action_inventory_files.NAME not in applied:
            statements = action_inventory_files.predecessor(statements)
        if taste_control_files.NAME not in applied:
            statements = taste_control_files.predecessor(statements)
        if audio_annotation_files.NAME not in applied:
            statements = audio_annotation_files.predecessor(statements)
        if tv_state_files.NAME not in applied:
            statements = tv_state_files.predecessor(statements)
        if choice_learning_files.NAME not in applied:
            statements = choice_learning_files.predecessor(statements)
        if retire_credit_checkpoint.NAME not in applied:
            statements = retire_credit_checkpoint.predecessor(statements)
        if managed_layout.NAME not in applied:
            statements = audio_file_layout.predecessor(statements)
            statements = metadata_file_layout.predecessor(statements)
        if remove_mix_choice_guards.NAME not in applied:
            statements = remove_mix_choice_guards.predecessor(statements)
        if remove_artist_credit_guards.NAME not in applied:
            statements = remove_artist_credit_guards.predecessor(statements)
        if remove_paid_description_guards.NAME not in applied:
            statements = remove_paid_description_guards.predecessor(statements)
        if remove_action_recovery_guards.NAME not in applied:
            statements = remove_action_recovery_guards.predecessor(statements)
        if remove_album_publication_guards.NAME not in applied:
            statements = remove_album_publication_guards.predecessor(statements)
        if remove_classifier_retirement_triggers.NAME not in applied:
            statements = remove_classifier_retirement_triggers.predecessor(statements)
        if remove_served_impression_triggers.NAME not in applied:
            statements = remove_served_impression_triggers.predecessor(statements)
        if remove_vibe_calculation_guards.NAME not in applied:
            statements = remove_vibe_calculation_guards.predecessor(statements)
        if remove_embedding_publication_guards.NAME not in applied:
            statements = remove_embedding_publication_guards.predecessor(statements)
        if remove_recommendation_publication_guards.NAME not in applied:
            statements = remove_recommendation_publication_guards.predecessor(statements)
        if remove_album_work_triggers.NAME not in applied:
            statements = remove_album_work_triggers.predecessor(statements)
        if remove_source_projection_triggers.NAME not in applied:
            statements = remove_source_projection_triggers.predecessor(statements)
        if remove_catalog_refresh_triggers.NAME not in applied:
            statements = remove_catalog_refresh_triggers.predecessor(statements)
        if remove_sample_embedding_triggers.NAME not in applied:
            statements = remove_sample_embedding_triggers.predecessor(statements)
        if remove_native_queue_triggers.NAME not in applied:
            statements = remove_native_queue_triggers.predecessor(statements)
        if remove_prepared_input_triggers.NAME not in applied:
            statements = remove_prepared_input_triggers.predecessor(statements)
        if remove_recovery_reference_triggers.NAME not in applied:
            statements = remove_recovery_reference_triggers.predecessor(statements)
        if remove_recovery_operation_triggers.NAME not in applied:
            statements = remove_recovery_operation_triggers.predecessor(statements)
        if remove_album_evidence_triggers.NAME not in applied:
            statements = remove_album_evidence_triggers.predecessor(statements)
        if remove_vibe_link_triggers.NAME not in applied:
            statements = remove_vibe_link_triggers.predecessor(statements)
        if remove_vibe_evidence_triggers.NAME not in applied:
            statements = remove_vibe_evidence_triggers.predecessor(statements)
        if remove_vibe_accuracy_triggers.NAME not in applied:
            statements = remove_vibe_accuracy_triggers.predecessor(statements)
        if remove_artist_credit_triggers.NAME not in applied:
            statements = remove_artist_credit_triggers.predecessor(statements)
        if remove_feedback_write_triggers.NAME not in applied:
            statements = remove_feedback_write_triggers.predecessor(statements)
        if remove_playlist_and_playback_refresh_triggers.NAME not in applied:
            statements = remove_playlist_and_playback_refresh_triggers.predecessor(statements)
        if remove_recommendation_input_triggers.NAME not in applied:
            statements = remove_recommendation_input_triggers.predecessor(statements)
        if remove_library_update_triggers.NAME not in applied:
            statements = remove_library_update_triggers.predecessor(statements)
        if retire_recommendation_counters.NAME not in applied:
            statements = retire_recommendation_counters.predecessor(statements)
        if storage_retention_and_trigger_fixes.NAME not in applied:
            statements = storage_retention_and_trigger_fixes.predecessor(statements)
        if retire_legacy_modes_and_mood_events.NAME not in applied:
            statements = retire_legacy_modes_and_mood_events.predecessor(statements)
        if simplify_recommendation_publication.NAME not in applied:
            statements = simplify_recommendation_publication.predecessor(statements)
        if drop_dead_schema_columns.NAME not in applied:
            statements = drop_dead_schema_columns.predecessor(statements)
        if optimize_schema_views.NAME not in applied:
            statements = optimize_schema_views.predecessor(statements)
        if consolidate_schema_triggers.NAME not in applied:
            statements = consolidate_schema_triggers.predecessor(statements)
    if vibe_version_removal.NAME not in applied:
        statements = vibe_version_removal.predecessor(statements)
    elif retire_vibe_labels.NAME not in applied:
        if conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='vibe_versions'").fetchone():
            statements = vibe_version_removal.grooming(statements)
        else:
            statements = vibe_version_removal.without_labels(statements)
    if radio_command_retirement.NAME not in applied:
        statements = radio_command_retirement.predecessor(statements)
    if source_metadata_checked.NAME not in applied:
        statements = source_metadata_checked.predecessor(statements)
    expected = _schema_contract(statements)
    if provenance_cutover.NAME not in applied and 'retire_metadata_evidence' in applied:
        expected['rec_served_impressions'] = ('table', _reference_table(
            'rec_served_impressions', recommendation_policy_retirement.IMPRESSION_REPLACEMENT.replace(
                'rec_served_impressions_replacement', 'rec_served_impressions')))
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        for name in ('ix_rec_served_pool', 'ix_rec_served_video_at'):
            expected[name] = baseline[name]
    if enrichment_preference_storage.NAME not in applied:
        for name in enrichment_preference_storage.TABLES:
            expected.pop(name, None)
    if playlist_merge_dismissal_storage.NAME not in applied:
        for name in (*playlist_merge_dismissal_storage.TABLES, playlist_merge_dismissal_storage.INDEX):
            expected.pop(name, None)
    if local_listening_playlist.NAME not in applied:
        sql = next(sql for sql in statements if sql.startswith('CREATE TABLE "collection_file_writes" ('))
        sql = sql.replace(local_listening_playlist.BACKUP_OWNER, local_listening_playlist.PREVIOUS_BACKUP_OWNER, 1)
        expected['collection_file_writes'] = ('table', _reference_table('collection_file_writes', sql))
        for name in local_listening_playlist.TRIGGERS:
            sql = next(sql for sql in statements if sql.startswith(f'CREATE TRIGGER {name} '))
            expected[name] = ('trigger', _tokens(sql.replace(local_listening_playlist.MEMBERSHIP,
                                                            local_listening_playlist.PREVIOUS_MEMBERSHIP, 1)))
    if artist_provider_reconciliation.NAME not in applied:
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        for name in artist_provider_reconciliation.TRIGGERS:
            expected[name] = baseline[name]
    if provider_outcomes.NAME not in applied:
        sql = next(sql for sql in statements
                   if sql.startswith('CREATE TABLE enrichment_provider_state ('))
        expected['enrichment_provider_state'] = ('table', _reference_table('enrichment_provider_state',
            sql.replace(', ' + provider_outcomes.COLUMN, '', 1)))
    if takeout_artist_origins.NAME not in applied:
        sql = next(sql for sql in statements
                   if sql.startswith('CREATE TABLE discovery_origins ('))
        expected['discovery_origins'] = ('table', _reference_table('discovery_origins',
            sql.replace(takeout_artist_origins.KINDS, takeout_artist_origins.OLD_KINDS, 1)
               .replace(', ' + takeout_artist_origins.COLUMN, '', 1)))
        expected.pop(takeout_artist_origins.INDEX)
    if vibe_prediction_intervals.NAME not in applied:
        sql = next(sql for sql in statements
                   if sql.startswith('CREATE TABLE "predictions" ('))
        expected['predictions'] = ('table', _reference_table('predictions',
            sql.replace(', ' + vibe_prediction_intervals.COLUMN, '', 1)))
    if action_app_mirror_target.NAME not in applied and remove_action_recovery_guards.NAME not in applied:
        for name in action_app_mirror_target.TRIGGERS:
            sql = next(sql for sql in statements
                       if sql.startswith(f'CREATE TRIGGER {name} '))
            expected[name] = ('trigger', _tokens(sql.replace(
                action_app_mirror_target.SCOPE_RULE,
                action_app_mirror_target.OLD_SCOPE_RULE, 1)))
    if action_history_retention.NAME not in applied and remove_action_recovery_guards.NAME not in applied:
        sql = next(sql for sql in statements
                   if sql.startswith(f'CREATE TRIGGER {action_history_retention.TRIGGER} '))
        expected[action_history_retention.TRIGGER] = ('trigger', _tokens(sql.replace(
            action_history_retention.NEW_WHEN,
            action_history_retention.OLD_WHEN, 1)))
    if playlist_mirror_storage.NAME not in applied:
        for table, columns in (('playlist_items', playlist_mirror_storage.ITEM_COLUMNS),
                               ('playlists', playlist_mirror_storage.PLAYLIST_COLUMNS)):
            sql = next(sql for sql in statements
                       if sql.startswith(f'CREATE TABLE {table} (') or
                       (table == 'playlist_items' and sql.startswith('CREATE TABLE "playlist_items" (')) or
                       (table == 'playlists' and sql.startswith('CREATE TABLE "playlists" (')))
            if table == 'playlist_items':
                sql = playlist_mirror_storage.before_item_columns(sql)
            else:
                for column in columns:
                    sql = sql.replace(', ' + column, '', 1)
            expected[table] = ('table', _reference_table(table, sql))
        sql = next(sql for sql in statements if sql.startswith('CREATE TABLE playlist_scopes ('))
        expected['playlist_scopes'] = ('table', _reference_table('playlist_scopes',
            sql.replace(playlist_mirror_storage.SCOPE_CHECK, playlist_mirror_storage.OLD_SCOPE_CHECK, 1)))
        for name in ('playlists_scope_insert', 'playlists_scope_update', 'playlists_membership_update',
                     'playlist_items_active_owner_insert', 'playlist_items_active_owner_update',
                     'immutable_playlist_scope_identity'):
            sql = next(sql for sql in statements if sql.startswith(f'CREATE TRIGGER {name} '))
            if name == 'playlists_membership_update':
                sql = sql.replace(playlist_mirror_storage.MEMBERSHIP_GUARD,
                                  playlist_mirror_storage.OLD_MEMBERSHIP_GUARD, 1)
            elif name == 'immutable_playlist_scope_identity':
                sql = sql.replace(playlist_mirror_storage.SCOPE_IDENTITY_GUARD,
                                  playlist_mirror_storage.OLD_SCOPE_IDENTITY_GUARD, 1)
            elif name.startswith('playlist_items_active_owner'):
                sql = sql.replace(playlist_mirror_storage.OWNER_GUARD,
                                  playlist_mirror_storage.OLD_OWNER_GUARD, 1)
            else:
                sql = sql.replace(playlist_mirror_storage.APP_GUARD,
                                  playlist_mirror_storage.OLD_APP_GUARD, 1)
            expected[name] = ('trigger', _tokens(sql))
    if playlist_occurrence_uniqueness.NAME not in applied:
        expected[playlist_occurrence_uniqueness.INDEX] = (
            'index', _tokens(playlist_occurrence_uniqueness.PREDECESSOR_SQL))
    if retire_archive_evidence_view.NAME not in applied:
        expected.update(_schema_contract([retire_archive_evidence_view.VIEW_SQL]))
    if retire_generic_proposals.NAME not in applied:
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        expected['rec_proposals'] = ('table', _reference_table('rec_proposals', retire_generic_proposals.TABLE_SQL))
        # These triggers still belong to the old table until C255 drops it.
        expected.update((name, definition) for name, definition in baseline.items()
                        if definition[0] == 'trigger' and 'rec_proposals' in definition[1]
                        and definition[1][definition[1].index('on') + 1] == 'rec_proposals')
    if source_pin_retirement.NAME not in applied:
        sql = next(sql for sql in statements if sql.startswith('CREATE TABLE "playlist_items" ('))
        if playlist_mirror_storage.NAME not in applied:
            sql = playlist_mirror_storage.before_item_columns(sql)
        expected['playlist_items'] = ('table', _reference_table('playlist_items', source_pin_retirement.predecessor_sql(sql)))
    if radio_recording_queues.NAME not in applied:
        for table, (old, new) in radio_recording_queues.REPLACEMENTS.items():
            sql = next(sql for sql in statements
                       if sql.startswith(f'CREATE TABLE {table} ('))
            expected[table] = ('table', _reference_table(table, sql.replace(new, old, 1)))
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        for name in (*radio_recording_queues.GUARDS, *radio_recording_queues.QUEUE_GUARDS):
            expected[name] = baseline[name]
    if vibe_source_priority.NAME not in applied:
        sql = next(sql for sql in statements if sql.startswith('CREATE VIEW served_vibe_fits AS'))
        expected['served_vibe_fits'] = ('view', _tokens(vibe_source_priority.predecessor(sql)))
    if vibe_score_storage.NAME not in applied:
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        expected['rec_vibe_pending'] = baseline['rec_vibe_pending']
        expected['served_vibe_fits'] = baseline['served_vibe_fits']
    if vibe_accuracy_revision.NAME not in applied:
        if vibe_score_storage.NAME in applied:
            sql = next(sql for sql in statements
                       if sql.startswith('CREATE TABLE rec_vibe_pending ('))
            expected['rec_vibe_pending'] = ('table', _reference_table(
                'rec_vibe_pending', sql.replace(', ' + vibe_accuracy_revision.COLUMN, '', 1)))
        for name in vibe_accuracy_revision.TRIGGERS:
            expected.pop(name)
    elif vibe_heuristic_cutover.NAME not in applied:
        # The two forecast triggers change at cutover. Validate the installed
        # predecessor definitions before running the migration.
        for name in vibe_heuristic_cutover.TRIGGERS:
            expected[name] = ('trigger', _tokens(vibe_accuracy_revision.statement(
                name, vibe_accuracy_revision.TRIGGERS[name])))
    if app_playlist_scopes.NAME not in applied:
        sql = next(sql for sql in statements if sql.startswith('CREATE TABLE playlist_scopes ('))
        sql = sql.replace(playlist_mirror_storage.SCOPE_CHECK, playlist_mirror_storage.OLD_SCOPE_CHECK, 1)
        for old, new in app_playlist_scopes.REPLACEMENTS:
            sql = sql.replace(new, old, 1)
        sql = sql.replace(',' + app_playlist_scopes.CONSTRAINT, '')
        if playlist_version_option_retirement.NAME not in applied:
            sql = playlist_version_option_retirement.predecessor_sql('playlist_scopes', sql)
        expected['playlist_scopes'] = ('table', _reference_table('playlist_scopes', sql))
        sql = next(sql for sql in statements if 'CREATE TABLE "playlists" (' in sql)
        if playlist_mirror_storage.NAME not in applied:
            for column in playlist_mirror_storage.PLAYLIST_COLUMNS:
                sql = sql.replace(', ' + column, '', 1)
        sql = sql.replace(app_playlist_scopes.PLAYLIST_CONSTRAINT, app_playlist_scopes.OLD_PLAYLIST_CONSTRAINT)
        if playlist_version_option_retirement.NAME not in applied:
            sql = playlist_version_option_retirement.predecessor_sql('playlists', sql)
        expected['playlists'] = ('table', _reference_table('playlists', sql))
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        for name in (*app_playlist_scopes.GUARDS, *app_playlist_scopes.REVISION_TRIGGERS):
            expected[name] = baseline[name]
    if playlist_version_option_retirement.NAME not in applied:
        for table in playlist_version_option_retirement.TABLES:
            if table in ('playlist_scopes', 'playlists') and app_playlist_scopes.NAME not in applied:
                continue
            sql = next(sql for sql in statements
                       if sql.startswith(f'CREATE TABLE {table} (') or
                       (table == 'playlists' and 'CREATE TABLE "playlists" (' in sql))
            if playlist_mirror_storage.NAME not in applied:
                for column in (playlist_mirror_storage.PLAYLIST_COLUMNS if table == 'playlists' else ()):
                    sql = sql.replace(', ' + column, '', 1)
                if table == 'playlist_scopes':
                    sql = sql.replace(playlist_mirror_storage.SCOPE_CHECK,
                                      playlist_mirror_storage.OLD_SCOPE_CHECK, 1)
            expected[table] = ('table', _reference_table(table,
                playlist_version_option_retirement.predecessor_sql(table, sql)))
    if current_playlists.NAME not in applied:
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        expected['active_playlists'] = baseline['active_playlists']
    if local_source_cutover.NAME not in applied and source_locators.NAME in applied:
        for name in (*source_locators.GUARDS, *source_locators.ALBUM_GUARDS):
            sql = next(sql for sql in statements
                       if sql.startswith(f'CREATE TRIGGER {name} '))
            expected[name] = ('trigger', _tokens(local_source_cutover.predecessor_trigger(sql, name)))
    if source_locators.NAME not in applied:
        table = 'track_sources'
        sql = next(sql for sql in statements if sql.startswith(f'CREATE TABLE {table} ('))
        if explicit_local_source_locator.NAME not in applied:
            sql = sql.replace(explicit_local_source_locator.CONSTRAINT,
                              explicit_local_source_locator.OLD_CONSTRAINT, 1)
        for column in source_locators.COLUMNS:
            sql = sql.replace(', ' + column, '')
        expected[table] = ('table', _reference_table(table, sql))
        for name in (source_locators.INDEX, *source_locators.GUARDS):
            expected.pop(name)
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        for name in source_locators.ALBUM_GUARDS:
            expected[name] = baseline[name]
    if explicit_local_source_locator.NAME not in applied and source_locators.NAME in applied:
        table = 'track_sources'
        sql = next(sql for sql in statements if sql.startswith(f'CREATE TABLE {table} ('))
        expected[table] = ('table', _reference_table(table, sql.replace(
            explicit_local_source_locator.CONSTRAINT, explicit_local_source_locator.OLD_CONSTRAINT, 1)))
    if recording_neighbor_edges.NAME not in applied:
        for name in recording_neighbor_edges.OWNERS:
            expected.pop(name)
    if enrichment_history_consolidation.NAME not in applied:
        for name, kind in (('recordings', 'TABLE'), ('catalog_tracks', 'VIEW')):
            sql = next(sql for sql in statements if sql.startswith(f'CREATE {kind} {name} '))
            sql = enrichment_history_consolidation.predecessor_sql(name, sql)
            if name == 'recordings':
                if enrichment_run_history.NAME not in applied:
                    sql = sql.replace(', ' + enrichment_run_history.COLUMN, '')
                expected[name] = ('table', _reference_table(name, sql))
            else:
                expected[name] = ('view', _tokens(sql))
    if album_description_attempts.NAME not in applied:
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        for name in (album_description_attempts.TABLE, album_description_attempts.ALBUM_INDEX,
                     album_description_attempts.OWNER_TRIGGER, album_description_attempts.OLD_POLICY_INDEX):
            expected[name] = baseline[name]
    if mix_recording_index.NAME not in applied:
        for name in mix_recording_index.INDEXES:
            expected.pop(name)
    if query_index_cleanup.NAME not in applied:
        for name in query_index_cleanup.ADDED_INDEXES:
            expected.pop(name, None)
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        for name in query_index_cleanup.DROPPED_INDEXES:
            expected[name] = baseline[name]
    if slow_sql_indexes.NAME not in applied:
        for name in slow_sql_indexes.ADDED_INDEXES:
            expected.pop(name, None)
    if recording_alias_index.NAME not in applied:
        for name in recording_alias_index.ADDED_INDEXES:
            expected.pop(name, None)
    if upload_recording_review_storage.NAME not in applied:
        table = 'recording_identifiers'
        sql = next(sql for sql in statements if sql.startswith(f'CREATE TABLE {table} ('))
        expected[table] = ('table', _reference_table(table, sql.replace(', ' + upload_recording_review_storage.COLUMN, '')))
        expected.pop(upload_recording_review_storage.INDEX)
    play_events_sql = next(sql for sql in statements if sql.startswith('CREATE TABLE "play_events" ('))
    if local_listening_playlist.NAME not in applied:
        play_events_sql = play_events_sql.replace(local_listening_playlist.OWNER, local_listening_playlist.PREVIOUS_OWNER, 1)
        expected['play_events'] = ('table', _reference_table('play_events', play_events_sql))
    if browser_listening_duration.NAME not in applied:
        expected.pop(browser_listening_duration.INDEX)
        sql = play_events_sql
        for column in browser_listening_duration.COLUMNS:
            sql = sql.replace(', ' + column, '', 1)
        sql = sql.replace(browser_listening_duration.OWNER, browser_listening_duration.PREVIOUS_OWNER, 1)
        expected['play_events'] = ('table', _reference_table('play_events', sql))
    if device_listening_storage.NAME not in applied:
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        for name in ('play_events', *device_listening_storage.VIEWS):
            expected[name] = baseline[name]
        expected.pop(device_listening_storage.INDEX)
        expected.pop(device_listening_storage.RECORDING_INDEX)
    if device_rating_storage.NAME not in applied:
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        expected['item_ratings'] = baseline['item_ratings']
        expected.pop(device_rating_storage.INDEX)
    if mixed_playlist_storage.NAME not in applied:
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        for name in (*mixed_playlist_storage.TABLES, *mixed_playlist_storage.OWNER_TRIGGERS):
            expected[name] = baseline[name]
            expected.pop(playlist_occurrence_uniqueness.INDEX, None)
    if steering_event_storage.NAME not in applied:
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        expected['player_events'] = baseline['player_events']
        if rebuild_history.NUMBERED_RETIREMENT not in applied:
            expected[rebuild_history.NUMBERED_TABLE] = baseline[rebuild_history.NUMBERED_TABLE]
        if recording_relationship_storage.NAME not in applied:
            for name in recording_relationship_storage.COLUMNS:
                expected[name] = baseline[name]
            owners = set(recording_relationship_storage.OWNERS)
            expected = {name: definition for name, definition in expected.items()
                        if name not in owners and not (
                            definition[0] in ('index', 'trigger') and 'on' in definition[1]
                            and definition[1][definition[1].index('on') + 1] in owners)}

    if live_taste_groups.NAME not in applied or recommendation_policy_retirement.NAME not in applied:
        baseline = _schema_contract(destination_schema.release_definition()['statements'])
        # The two cutovers follow all earlier structural migrations. Restore
        # their predecessor owners for admission before either change runs.
        if live_taste_groups.NAME not in applied:
            for name in ('taste_groups', 'group_members'):
                expected[name] = baseline[name]
            expected.pop('ix_group_members_group', None)
        if recommendation_policy_retirement.NAME not in applied:
            for name in ('recommendation_policies', 'rec_served_impressions',
                         'recommendation_pools', 'recommendation_surface_pools'):
                expected[name] = baseline[name]
            if radio_recording_queues.NAME not in applied:
                expected['radio_sessions'] = baseline['radio_sessions']
            else:
                sql = next(sql for sql in statements
                           if sql.startswith('CREATE TABLE radio_sessions ('))
                sql = sql.replace(
                    ',\n CHECK (',
                    ", policy_roots TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(policy_roots) "
                    "AND json_type(policy_roots)='object'),\n CHECK (", 1)
                expected['radio_sessions'] = ('table', _reference_table('radio_sessions', sql))
            generation_sql = next(sql for sql in statements
                                  if 'CREATE TABLE "recommendation_generations" (' in sql)
            generation_sql = generation_sql.replace(
                'external_key TEXT NOT NULL UNIQUE CHECK(length(external_key)>0),',
                'external_key TEXT NOT NULL UNIQUE CHECK(length(external_key)>0),'
                'policy_version TEXT NOT NULL REFERENCES recommendation_policies(version),', 1)
            if live_taste_groups.NAME not in applied:
                generation_sql = generation_sql.replace(
                    'policy_version TEXT NOT NULL REFERENCES recommendation_policies(version),',
                    'policy_version TEXT NOT NULL REFERENCES recommendation_policies(version),'
                    'group_generation_id INTEGER REFERENCES group_generations(id),', 1)
            expected['recommendation_generations'] = (
                'table', _reference_table('recommendation_generations', generation_sql))
            expected['immutable_recommendation_pool'] = baseline['immutable_recommendation_pool']
            expected['complete_recommendation_pool_selection'] = baseline['complete_recommendation_pool_selection']
        if live_taste_groups.NAME not in applied:
            expected['immutable_recommendation_generation'] = baseline['immutable_recommendation_generation']
        elif recommendation_policy_retirement.NAME not in applied:
            expected['immutable_recommendation_generation'] = (
                'trigger', _tokens(live_taste_groups.IMMUTABLE_RECOMMENDATION))
        # The release baseline contains all owners retired by these cutovers.
        # Earlier retirements of the migration ledger and album policy index
        # are handled by their own branches above.
        for name in baseline.keys() - expected.keys():
            if name in ('schema_migrations', 'ix_album_description_policy'):
                continue
            if 'group' in name:
                if live_taste_groups.NAME not in applied:
                    expected[name] = baseline[name]
            elif recommendation_policy_retirement.NAME not in applied:
                expected[name] = baseline[name]

    _validate(
        conn,
        expected,
        foreign_keys=foreign_keys,
        data=data,
        retired_settings_done=retire_settings_json_and_runtime_state.NAME in applied,
        retired_orphans_done=retire_orphan_settings_keys.NAME in applied,
    )


def _validate(
    conn,
    expected_contract,
    *,
    foreign_keys=True,
    data=True,
    retired_settings_done=True,
    retired_orphans_done=True,
):
    from yt_playlist.repos import metadata_selections
    from yt_playlist.repos.schema_inspection import catalog_rows
    from . import metadata_runtime_cutover

    objects = {name: (kind, sql) for name, kind, sql in catalog_rows(conn)}
    retired_track_sources = ('catalog_entries', 'catalog_metadata_state', 'youtube_items',
                             'library_memberships', 'tracks', 'playable_library_tracks',
                             'catalog_enrichment_tracks')
    if any(name in objects for name in retired_track_sources) or objects.get('unresolved_items', (None,))[0] == 'table':
        raise MigrationError('Retired track source storage remains')
    if 'taste_modes' in objects:
        raise MigrationError('Retired taste mode storage remains')
    has_predecessor_evidence = 'metadata_deliveries' in objects
    if metadata_runtime_cutover.runtime_active(conn) and has_predecessor_evidence:
        runtime_views = metadata_runtime_cutover.predecessor_runtime_views()
    else:
        runtime_views = {}
    if not runtime_views and has_predecessor_evidence:
        # The frozen release snapshot is the exact installed predecessor. Keep
        # its view definitions in the upgrade validator, not in serving code.
        previous = destination_schema.release_definition()['statements']
        runtime_views = {name: next(sql for sql in previous if sql.startswith('CREATE VIEW ' + name + ' '))
                         for name in ('enrichment_conflict', 'item_field_sources', 'recording_field_sources')}
    for name, (kind, expected) in expected_contract.items():
        actual = objects.get(name)
        if actual is None or actual[0] != kind:
            raise MigrationError(f'Missing current {kind}: {name}')
        if kind == 'table':
            observed = _table(conn, name, actual[1])
            if not expected[0].items() <= observed[0].items() or observed[1:] != expected[1:]:
                raise MigrationError(f'Incompatible current table/constraint: {name}')
        else:
            if kind == 'view' and name in runtime_views:
                expected = _tokens(runtime_views[name])
            if _tokens(actual[1]) != expected:
                raise MigrationError(f'Incompatible current {kind}: {name}')
    if foreign_keys and conn.execute('PRAGMA foreign_key_check').fetchone():
        raise MigrationError('Invalid current foreign-key reference')
    if not retired_settings_done:
        keys = tuple(_LEGACY_SEED_SETTINGS)
        slots = ','.join('?' for _ in keys)
        initialized = dict(conn.execute('SELECT key,value FROM settings WHERE key IN (' + slots + ')', keys).fetchall())
        for key in keys:
            if key not in initialized:
                raise MigrationError(f'Missing initialized schema setting: {key}')
        if initialized['catalog_identity_version'] != '2':
            raise MigrationError('Incompatible initialized catalog identity version')
    else:
        from .retire_settings_json_and_runtime_state import validate as validate_retired_settings
        validate_retired_settings(conn)
    if retired_orphans_done:
        from .retire_orphan_settings_keys import validate as validate_orphan_settings
        validate_orphan_settings(conn)
    if data:
        _validate_data(conn)
    for table, column in (('rec_musical_sources', 'payload'),
                          ('enrichment_provider_state', 'fields_json')):
        if any(row[1] == column for row in conn.execute(f'PRAGMA main.table_xinfo({table})')):
            raise MigrationError(f'Superseded metadata value store remains: {table}.{column}')
    if any(name in objects for name in ('audio_vibe_samples', 'rec_vibe_tracks', 'rec_vibe_groups')):
        raise MigrationError('Superseded vibe stores remain')
    for name in ('rec_mood', 'audio_vibe_feedback', 'audio_vibe_labels', 'audio_session_labels',
                     'rec_vectors', 'rec_content_vectors', 'rec_discovered_content_vectors',
                     'rec_artist_vectors', 'rec_artist_content_vectors', 'rec_prepared_content',
                     'rec_serving_policies', 'rec_policy_bases', 'rec_policy_variants',
                     'rec_group_generations', 'rec_group_identities', 'rec_group_definitions', 'rec_group_members',
                     'rec_group_unknown', 'rec_group_lineage', 'rec_group_head', 'rec_group_publications',
                     'rec_group_builds', 'rec_group_graph', 'rec_group_assignments',
                     'rec_proposal_cache_heads', 'rec_proposal_cache_chunks', 'rec_proposal_cache_builds',
                     'track_artists', 'metadata_findings', 'identity_state_archive', 'legacy_track_evidence', 'legacy_enrichment_attempts',
                     'playlist_group', 'hidden_playlists', 'overlap_ignored', 'playlist_provenance',
                     'album_library_memberships', 'album_library_revisions', 'album_library_snapshots',
                     'album_library_legacy_cohort', 'history_items', 'history_snapshots', 'legacy_listening_observations'):
        if name in objects:
            raise MigrationError(f'Superseded current owner remains: {name}')
    if 'rec_proposals' not in expected_contract and 'rec_proposals' in objects:
        raise MigrationError('Retired generic recommendation table remains')
    if 'rec_proposals' in expected_contract and conn.execute('SELECT 1 FROM rec_proposals LIMIT 1').fetchone():
        raise MigrationError('Retired generic recommendation state remains')
    if conn.execute("SELECT 1 FROM settings WHERE key IN ('radio_seed_offer','rec_autotune_result',"
                    "'taste_settings_checkpoint_v1','taste_comparison_baseline_v2','ppr_experiment_decisions',"
                    "'spotify_library_import_job') LIMIT 1").fetchone():
        raise MigrationError('Retired saved state remains in settings')


def _validate_data(conn):
    checks = (
        ('Invalid generated-play policy',
         'SELECT 1 FROM play_events WHERE is_generated IS NOT NULL AND is_generated NOT IN (0,1) LIMIT 1'),
        ('Missing exact-event calendar projection',
         'SELECT 1 FROM play_events pe LEFT JOIN play_event_calendar c ON c.event_id=pe.id WHERE c.event_id IS NULL LIMIT 1'),
        ('Invalid playlist scope ownership',
         'SELECT 1 FROM playlists p WHERE p.account_id IS NOT NULL AND NOT EXISTS '
         '(SELECT 1 FROM playlist_scopes s WHERE s.id=p.playlist_scope_id '
         "AND ((s.kind='account' AND s.account_id=p.account_id AND s.provider_playlist_id IN ('LM','SE')) "
         "OR (s.kind='shared' AND s.account_id IS NULL AND s.provider_playlist_id NOT IN ('LM','SE')) "
         "OR (s.kind='app' AND s.account_id IS NULL) "
         "OR (p.is_current=0 AND (s.kind<>'account' OR s.account_id=p.account_id)))) LIMIT 1"),
        ('Colliding playlist positions',
         'SELECT 1 FROM playlist_tracks GROUP BY playlist_id,position HAVING COUNT(*)>1 LIMIT 1'),
        ('Invalid playlist position',
         "SELECT 1 FROM playlist_tracks WHERE typeof(position)<>'integer' OR position<0 LIMIT 1"),
        ('Discovery representative belongs to another recording',
         'SELECT 1 FROM recordings r JOIN track_sources e ON e.id=r.discovery_entry_id '
         'WHERE r.id<>e.recording_id LIMIT 1'),
        ('Album representations require exactly one preferred provider ID',
         'SELECT 1 FROM album_provider_ids GROUP BY album_id,provider HAVING SUM(is_primary)<>1 LIMIT 1'),
        ('Historical capture receipt does not match its observation',
         'SELECT 1 FROM listening_observations WHERE capture_id IS NOT NULL AND '
         "(last_observed_at IS NOT first_observed_at OR source_day IS NOT date(first_observed_at,'unixepoch') "
         'OR day IS NOT source_day) LIMIT 1'),
    )
    for message, sql in checks:
        if conn.execute(sql).fetchone():
            raise MigrationError(message)
    if conn.execute(
            'SELECT 1 FROM artists old JOIN artists target ON target.id=old.redirect_artist_id '
        'WHERE target.provisional<>0 '
            'OR target.redirect_artist_id IS NOT NULL '
            'OR EXISTS(SELECT 1 FROM artist_provider_ids WHERE artist_id=old.id) '
            'OR NOT EXISTS(SELECT 1 FROM artist_provider_ids WHERE artist_id=target.id) LIMIT 1').fetchone():
        raise MigrationError('Artist redirect requires identity evidence and canonical target')
    if 'redirect_source' in {row[1] for row in conn.execute('PRAGMA table_info(artists)')}:
        from .artist_provider_reconciliation import PROOF
        if conn.execute('SELECT 1 FROM artists old WHERE old.redirect_artist_id IS NOT NULL '
                        f'AND old.provisional<>1 AND NOT COALESCE(({PROOF.replace("NEW.", "old.")}),0) LIMIT 1').fetchone():
            raise MigrationError('Artist redirect requires retained identity evidence')
    else:
        from yt_playlist.repos.artist_catalog import confirmed_redirect_proof
        from yt_playlist.repos.state_document_files import REDIRECTS
        for row in conn.execute('SELECT id FROM artists WHERE redirect_artist_id IS NOT NULL AND provisional<>1'):
            if not confirmed_redirect_proof((REDIRECTS.read(conn, f'artist:{row[0]}') or {}).get('source')):
                raise MigrationError('Artist redirect requires retained identity evidence')
    if conn.execute('SELECT 1 FROM discovered_artists WHERE artist_id IS NULL LIMIT 1').fetchone():
        raise MigrationError('Unresolved artist state: discovered_artists')
