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
RETIRED_SETTINGS = (
    'rec_param:bandit_exploration', 'rec_param:bandit_size_power',
    'experiment_decision_history', 'taste_session_weights_v1', 'local_filename_formats',
    'last_plays_sync_at', 'verified_imports_repaired', 'takeout_imported_at', 'spotify_imported_at',
    'spotify_library_imported_at', 'home_mix_vibe', 'home_mix_tuning_updated_at',
    'home_mix_vibe_updated_at', 'home_revisit_cursor', 'artist_start_music_draft',
    'radio_used_seed_menu', 'rec_selection_paused', 'bridge_paired', 'enrich_active_run_id',
    'enrich_caught_up_at', 'content_fit_version', 'graph_initial_sweep_complete',
    'catalog_identity_version', 'discovery_enrichment_audit_requeued', 'enrich_ts_backfilled',
    'enrich_unattempted_batch_repaired', 'like_ratchet_repaired', 'playlist_created_at_backfilled',
    'metadata_runtime_active', 'group_input_serial', 'recording_mix_selection_ready',
    'playlist_recipe_id_high_water', 'playlist_canvas_id_high_water', 'metadata_choice_id_high_water',
    'metadata_history_high_water', 'confirmed_rating_action_id_high_water',
    'recording_relationship_revision', 'recommendation_refresh_revision',
    'recommendation_refresh_acknowledged', 'auto_sync_plays', 'bridge_token',
    'discovery:album_cursor', 'home_stance', 'radio_active', 'rec_content_cov_bucket',
    'repair_phantom_takeout_seen', 'trend_spotlight_last_shown_at', 'trend_spotlight_last_signature',
)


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


def validate(conn, *, foreign_keys=True, data=True):
    from yt_playlist.repos.schema_inspection import catalog_rows
    from ..sql import in_placeholders
    from . import regular

    applied = regular.validate(conn)
    if destination_schema.RELEASE_CHANGE < applied < len(regular.CHANGES):
        # A restart between commits has only the applied changes' validators.
        # The compiled destination becomes valid after the last pending change.
        if foreign_keys or data:
            raise MigrationError('Complete the pending schema upgrade before auditing this database')
        return applied
    document = (destination_schema.release_definition() if applied == destination_schema.RELEASE_CHANGE
                else destination_schema.definition())
    expected_contract = _schema_contract(document['destination_statements'])
    objects = {}
    for name, kind, sql in catalog_rows(conn):
        if kind == 'trigger' and name not in expected_contract:
            raise MigrationError(f'Unexpected persistent trigger: {name}')
        objects[name] = kind, sql
    retired_track_sources = ('catalog_entries', 'catalog_metadata_state', 'youtube_items',
                             'library_memberships', 'tracks', 'playable_library_tracks',
                             'catalog_enrichment_tracks')
    if any(name in objects for name in retired_track_sources) or objects.get('unresolved_items', (None,))[0] == 'table':
        raise MigrationError('Retired track source storage remains')
    if 'taste_modes' in objects:
        raise MigrationError('Retired taste mode storage remains')
    if 'metadata_deliveries' in objects:
        raise MigrationError('Retired metadata delivery storage remains')
    for name, (kind, expected) in expected_contract.items():
        actual = objects.get(name)
        if actual is None or actual[0] != kind:
            raise MigrationError(f'Missing current {kind}: {name}')
        if kind == 'table':
            observed = _table(conn, name, actual[1])
            if observed != expected:
                raise MigrationError(f'Incompatible current table/constraint: {name}')
        else:
            if _tokens(actual[1]) != expected:
                raise MigrationError(f'Incompatible current {kind}: {name}')
    if foreign_keys and conn.execute('PRAGMA foreign_key_check').fetchone():
        raise MigrationError('Invalid current foreign-key reference')
    key = conn.execute(f'SELECT key FROM settings WHERE key IN ({in_placeholders(RETIRED_SETTINGS)}) '
                       "OR key GLOB 'discovery:scanned:*' LIMIT 1", RETIRED_SETTINGS).fetchone()
    if key:
        raise MigrationError('Retired settings key remains: ' + key[0])
    if data:
        _validate_data(conn)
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
    return applied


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
    from yt_playlist.repos.artist_catalog import confirmed_redirect_proof
    from yt_playlist.repos.state_document_files import REDIRECTS
    for row in conn.execute('SELECT id FROM artists WHERE redirect_artist_id IS NOT NULL AND provisional<>1'):
        if not confirmed_redirect_proof((REDIRECTS.read(conn, f'artist:{row[0]}') or {}).get('source')):
            raise MigrationError('Artist redirect requires retained identity evidence')
    if conn.execute('SELECT 1 FROM discovered_artists WHERE artist_id IS NULL LIMIT 1').fetchone():
        raise MigrationError('Unresolved artist state: discovered_artists')
