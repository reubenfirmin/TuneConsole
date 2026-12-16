"""Remove distributed build leases and staged-pool JSON from recommendation publication (#1999)."""
import re

from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'simplify_recommendation_publication'

_OBJECT = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|TRIGGER|INDEX) ["`]?([^\s("`]+)')

DROPPED_COLUMNS = ('build_owner', 'build_expires_at', 'staged_pool_ids')
DROPPED_INDEXES = (
    'ix_recommendation_build_expiry',
    'ix_recommendation_generations_staged_pools',
)
ADDED_INDEXES = ('uq_recommendation_sealed_pool_digest',)
DROPPED_TRIGGERS = (
    'recommendation_published_lease',
    'staged_recommendation_pool_delete',
    'validate_recommendation_staged_pools',
)

GENERATION_COLUMNS = (
    'id', 'external_key', 'output_digest', 'bundle_required', 'input_revision',
    'revision_reason', 'status', 'created_at', 'published_at',
    'presence', 'comfort_pool', 'year_low', 'year_high', 'full_pools', 'unmodeled',
    'musical_generation', 'radio_generation', 'radio_space', 'intensity_version',
    'radio_profile_version', 'vibe_version', 'vibe_profile_version',
    'clicked_lane', 'clicked_epoch', 'clicked_built_at',
    'clicked_include_genres', 'clicked_avoid_genres', 'evidence_roots',
)

POOL_COLUMNS = (
    'id', 'pool_key', 'input_fingerprint', 'content_digest',
    'purpose', 'eligible_count', 'complete', 'retiring',
)

NEW_GENERATIONS_TABLE = (
    'CREATE TABLE recommendation_generations ('
    'id INTEGER PRIMARY KEY AUTOINCREMENT,'
    'external_key TEXT NOT NULL UNIQUE CHECK(length(external_key)>0),'
    "output_digest TEXT NOT NULL CHECK(length(output_digest)=64 AND output_digest NOT GLOB '*[^0-9a-f]*'),"
    "bundle_required INTEGER NOT NULL DEFAULT 0 CHECK(typeof(bundle_required)='integer' AND bundle_required IN (0,1)),"
    "input_revision INTEGER CHECK(input_revision IS NULL OR (typeof(input_revision)='integer' AND input_revision>=0)),"
    "revision_reason TEXT CHECK(revision_reason='legacy_not_recorded'),"
    "status TEXT NOT NULL DEFAULT 'building' CHECK(status IN ('building','published','retiring')),"
    "created_at REAL NOT NULL CHECK(typeof(created_at) IN ('real','integer') AND abs(created_at)<=1.7976931348623157e308),"
    "published_at REAL CHECK(published_at IS NULL OR (typeof(published_at) IN ('real','integer') AND abs(published_at)<=1.7976931348623157e308)), "
    'presence INTEGER CHECK(presence BETWEEN 0 AND 2047), '
    "comfort_pool INTEGER CHECK(typeof(comfort_pool)='integer' AND comfort_pool>=0 OR comfort_pool IS NULL), "
    "year_low INTEGER CHECK(typeof(year_low)='integer' OR year_low IS NULL), "
    "year_high INTEGER CHECK(year_high IS NULL AND year_low IS NULL OR typeof(year_high)='integer' AND year_low IS NOT NULL AND year_low<=year_high), "
    'full_pools INTEGER CHECK(full_pools IN (0,1)), '
    'unmodeled INTEGER CHECK(unmodeled IN (0,1)), '
    'musical_generation TEXT, radio_generation TEXT, radio_space TEXT, '
    "intensity_version INTEGER CHECK(typeof(intensity_version)='integer' AND intensity_version>=0 OR intensity_version IS NULL), "
    'radio_profile_version TEXT, vibe_version TEXT, vibe_profile_version TEXT, '
    "clicked_lane TEXT CHECK(clicked_lane IN ('wheelhouse','explore','comfort','temporal')), "
    "clicked_epoch INTEGER CHECK(clicked_epoch IS NULL OR (typeof(clicked_epoch)='integer' AND clicked_epoch>=0)), "
    'clicked_built_at REAL CHECK(abs(clicked_built_at)<=1.7976931348623157e308), '
    "clicked_include_genres TEXT CHECK(clicked_include_genres IS NULL OR json_type(clicked_include_genres) IS 'array'), "
    "clicked_avoid_genres TEXT CHECK(clicked_avoid_genres IS NULL OR json_type(clicked_avoid_genres) IS 'array'), "
    "evidence_roots TEXT NOT NULL DEFAULT '[]' CHECK(json_type(evidence_roots)='array' AND (evidence_roots='[]' OR status='published')),"
    'CHECK((input_revision IS NOT NULL AND revision_reason IS NULL) OR (input_revision IS NULL AND revision_reason IS NOT NULL)),'
    "CHECK((status='building' AND published_at IS NULL) OR status='retiring' OR (status='published' AND published_at IS NOT NULL)))"
)

OLD_GENERATIONS_TABLE = (
    'CREATE TABLE "recommendation_generations" ('
    'id INTEGER PRIMARY KEY AUTOINCREMENT,'
    'external_key TEXT NOT NULL UNIQUE CHECK(length(external_key)>0),'
    "output_digest TEXT NOT NULL CHECK(length(output_digest)=64 AND output_digest NOT GLOB '*[^0-9a-f]*'),"
    "bundle_required INTEGER NOT NULL DEFAULT 0 CHECK(typeof(bundle_required)='integer' AND bundle_required IN (0,1)),"
    "input_revision INTEGER CHECK(input_revision IS NULL OR (typeof(input_revision)='integer' AND input_revision>=0)),"
    "revision_reason TEXT CHECK(revision_reason='legacy_not_recorded'),"
    "status TEXT NOT NULL DEFAULT 'building' CHECK(status IN ('building','ready','published','retiring')),"
    "created_at REAL NOT NULL CHECK(typeof(created_at) IN ('real','integer') AND abs(created_at)<=1.7976931348623157e308),"
    "published_at REAL CHECK(published_at IS NULL OR (typeof(published_at) IN ('real','integer') AND abs(published_at)<=1.7976931348623157e308)), "
    'build_owner TEXT CHECK(length(build_owner)>0), '
    "build_expires_at REAL CHECK((build_owner IS NULL)=(build_expires_at IS NULL) AND (build_expires_at IS NULL OR typeof(build_expires_at) IN ('integer','real') AND abs(build_expires_at)<=1.7976931348623157e308)), "
    'presence INTEGER CHECK(presence BETWEEN 0 AND 2047), '
    "comfort_pool INTEGER CHECK(typeof(comfort_pool)='integer' AND comfort_pool>=0 OR comfort_pool IS NULL), "
    "year_low INTEGER CHECK(typeof(year_low)='integer' OR year_low IS NULL), "
    "year_high INTEGER CHECK(year_high IS NULL AND year_low IS NULL OR typeof(year_high)='integer' AND year_low IS NOT NULL AND year_low<=year_high), "
    'full_pools INTEGER CHECK(full_pools IN (0,1)), '
    'unmodeled INTEGER CHECK(unmodeled IN (0,1)), '
    'musical_generation TEXT, radio_generation TEXT, radio_space TEXT, '
    "intensity_version INTEGER CHECK(typeof(intensity_version)='integer' AND intensity_version>=0 OR intensity_version IS NULL), "
    'radio_profile_version TEXT, vibe_version TEXT, vibe_profile_version TEXT, '
    "clicked_lane TEXT CHECK(clicked_lane IN ('wheelhouse','explore','comfort','temporal')), "
    "clicked_epoch INTEGER CHECK(clicked_epoch IS NULL OR (typeof(clicked_epoch)='integer' AND clicked_epoch>=0)), "
    'clicked_built_at REAL CHECK(abs(clicked_built_at)<=1.7976931348623157e308), '
    "clicked_include_genres TEXT CHECK(clicked_include_genres IS NULL OR json_type(clicked_include_genres) IS 'array'), "
    "clicked_avoid_genres TEXT CHECK(clicked_avoid_genres IS NULL OR json_type(clicked_avoid_genres) IS 'array'), "
    "staged_pool_ids TEXT NOT NULL DEFAULT '[]' CHECK(json_type(staged_pool_ids)='array'), "
    "evidence_roots TEXT NOT NULL DEFAULT '[]' CHECK(json_type(evidence_roots)='array' AND (evidence_roots='[]' OR status='published')),"
    'CHECK((input_revision IS NOT NULL AND revision_reason IS NULL) OR (input_revision IS NULL AND revision_reason IS NOT NULL)),'
    "CHECK((status IN ('building','ready') AND published_at IS NULL) OR status='retiring' OR (status='published' AND published_at IS NOT NULL)))"
)

NEW_POOLS_TABLE = (
    'CREATE TABLE recommendation_pools ('
    'id INTEGER PRIMARY KEY AUTOINCREMENT,'
    'pool_key TEXT NOT NULL CHECK(length(pool_key)>0),'
    "input_fingerprint TEXT NOT NULL CHECK(length(input_fingerprint)=64 AND input_fingerprint NOT GLOB '*[^0-9a-f]*'),"
    "content_digest TEXT NOT NULL CHECK(length(content_digest)=64 AND content_digest NOT GLOB '*[^0-9a-f]*'),"
    "purpose TEXT NOT NULL CHECK(purpose IN ('card','radio','ppr','vibe','temporal','fresh')),"
    "eligible_count INTEGER NOT NULL CHECK(typeof(eligible_count)='integer' AND eligible_count>=0),"
    "complete INTEGER NOT NULL DEFAULT 0 CHECK(typeof(complete)='integer' AND complete IN (0,1)), "
    'retiring INTEGER NOT NULL DEFAULT 0 CHECK(retiring IN (0,1)))'
)

OLD_POOLS_TABLE = NEW_POOLS_TABLE.replace(
    'content_digest TEXT NOT NULL CHECK(',
    'content_digest TEXT NOT NULL UNIQUE CHECK(',
    1,
)

SEALED_POOL_INDEX = (
    'CREATE UNIQUE INDEX uq_recommendation_sealed_pool_digest '
    'ON recommendation_pools(content_digest) WHERE complete=1 AND retiring=0'
)

EVIDENCE_ROOTS_INDEX = (
    'CREATE INDEX ix_recommendation_generations_evidence_roots '
    "ON recommendation_generations(id) WHERE evidence_roots<>'[]'"
)

OLD_INDEXES = (
    'CREATE INDEX ix_recommendation_build_expiry '
    'ON recommendation_generations(build_expires_at,id) WHERE build_expires_at IS NOT NULL',
    'CREATE INDEX ix_recommendation_generations_staged_pools '
    "ON recommendation_generations(id) WHERE staged_pool_ids<>'[]'",
)

NEW_TRIGGERS = {
    'complete_recommendation_generation': (
        'CREATE TRIGGER complete_recommendation_generation BEFORE UPDATE OF status ON recommendation_generations '
        "WHEN NEW.status='published' AND ("
        'NOT EXISTS(SELECT 1 FROM recommendation_generation_surfaces WHERE generation_id=OLD.id) '
        'OR (OLD.bundle_required=1 AND NEW.presence IS NULL) '
        'OR EXISTS(SELECT 1 FROM recommendation_generation_surfaces s WHERE s.generation_id=OLD.id AND ('
        's.pool_count<>(SELECT count(*) FROM recommendation_surface_pools m '
        'WHERE m.generation_id=s.generation_id AND m.surface=s.surface) '
        'OR s.output_count<>(SELECT count(*) FROM recommendation_chunks o '
        'WHERE o.generation_id=s.generation_id AND o.surface=s.surface)))) '
        "BEGIN SELECT RAISE(ABORT,'Recommendation publication is incomplete'); END"
    ),
    'recommendation_generation_transition': (
        'CREATE TRIGGER recommendation_generation_transition BEFORE UPDATE OF status,published_at ON recommendation_generations '
        "WHEN NOT ((OLD.status='building' AND NEW.status='published' AND NEW.published_at IS NOT NULL) "
        "OR (OLD.status IN ('building','published') AND NEW.status='retiring' AND NEW.published_at IS OLD.published_at "
        'AND NOT EXISTS(SELECT 1 FROM recommendation_generation_surfaces WHERE selected=1 AND generation_id=OLD.id) '
        "AND OLD.evidence_roots='[]')) "
        "BEGIN SELECT RAISE(ABORT,'Invalid recommendation publication transition'); END"
    ),
    'retained_recommendation_pool': (
        'CREATE TRIGGER retained_recommendation_pool BEFORE UPDATE OF retiring ON recommendation_pools '
        'WHEN NEW.retiring=1 AND OLD.retiring=0 AND ('
        'EXISTS(SELECT 1 FROM recommendation_surface_pools WHERE pool_id=NEW.id) OR '
        'EXISTS(SELECT 1 FROM recommendation_chunks WHERE pool_id=NEW.id)) '
        "BEGIN SELECT RAISE(ABORT,'Recommendation pool still has an owner'); END"
    ),
    'frozen_recommendation_candidates_delete': (
        'CREATE TRIGGER frozen_recommendation_candidates_delete BEFORE DELETE ON recommendation_candidates '
        'WHEN EXISTS(SELECT 1 FROM recommendation_pools p WHERE p.id=OLD.pool_id AND p.complete=1 AND '
        'EXISTS(SELECT 1 FROM recommendation_surface_pools m WHERE m.pool_id=p.id)) '
        "BEGIN SELECT RAISE(ABORT,'Recommendation candidate content is immutable'); END"
    ),
}

OLD_TRIGGERS = {
    'complete_recommendation_generation': NEW_TRIGGERS['complete_recommendation_generation'].replace(
        "WHEN NEW.status='published'", "WHEN NEW.status='ready'", 1
    ),
    'recommendation_generation_transition': (
        'CREATE TRIGGER recommendation_generation_transition BEFORE UPDATE OF status,published_at ON recommendation_generations '
        "WHEN NOT ((OLD.status='building' AND NEW.status='ready' AND NEW.published_at IS NULL) "
        "OR (OLD.status='ready' AND NEW.status='published' AND NEW.published_at IS NOT NULL) "
        "OR (OLD.status IN ('building','ready','published') AND NEW.status='retiring' AND NEW.published_at IS OLD.published_at "
        'AND NOT EXISTS(SELECT 1 FROM recommendation_generation_surfaces WHERE selected=1 AND generation_id=OLD.id) '
        "AND OLD.evidence_roots='[]')) "
        "BEGIN SELECT RAISE(ABORT,'Invalid recommendation publication transition'); END"
    ),
    'retained_recommendation_pool': (
        'CREATE TRIGGER retained_recommendation_pool BEFORE UPDATE OF retiring ON recommendation_pools\n'
        '        WHEN NEW.retiring=1 AND OLD.retiring=0 AND (\n'
        '            EXISTS(SELECT 1 FROM recommendation_surface_pools WHERE pool_id=NEW.id) OR\n'
        '            EXISTS(SELECT build.id FROM recommendation_generations build '
        'INDEXED BY ix_recommendation_generations_staged_pools,json_each(build.staged_pool_ids) claim '
        "WHERE build.staged_pool_ids<>'[]' AND claim.value=NEW.id) OR\n"
        '            EXISTS(SELECT 1 FROM recommendation_chunks WHERE pool_id=NEW.id))\n'
        "        BEGIN SELECT RAISE(ABORT,'Recommendation pool still has an owner'); END"
    ),
    'frozen_recommendation_candidates_delete': (
        'CREATE TRIGGER frozen_recommendation_candidates_delete BEFORE DELETE ON recommendation_candidates '
        'WHEN EXISTS(SELECT 1 FROM recommendation_pools p WHERE p.id=OLD.pool_id AND p.complete=1 AND ('
        'EXISTS(SELECT 1 FROM recommendation_surface_pools m WHERE m.pool_id=p.id) OR '
        'EXISTS(SELECT build.id FROM recommendation_generations build '
        'INDEXED BY ix_recommendation_generations_staged_pools,json_each(build.staged_pool_ids) claim '
        "WHERE build.staged_pool_ids<>'[]' AND claim.value=p.id))) "
        "BEGIN SELECT RAISE(ABORT,'Recommendation candidate content is immutable'); END"
    ),
    'recommendation_published_lease': (
        'CREATE TRIGGER recommendation_published_lease BEFORE UPDATE OF build_owner ON recommendation_generations\n'
        "        WHEN NEW.build_owner IS NULL AND NEW.staged_pool_ids<>'[]'\n"
        "        BEGIN SELECT RAISE(ABORT,'Recommendation publication has unfinished pools'); END"
    ),
    'staged_recommendation_pool_delete': (
        'CREATE TRIGGER staged_recommendation_pool_delete BEFORE DELETE ON recommendation_pools\n'
        '        WHEN EXISTS(SELECT build.id FROM recommendation_generations build '
        'INDEXED BY ix_recommendation_generations_staged_pools,json_each(build.staged_pool_ids) claim '
        "WHERE build.staged_pool_ids<>'[]' AND claim.value=OLD.id)\n"
        "        BEGIN SELECT RAISE(ABORT,'Recommendation pool still has a build owner'); END"
    ),
    'validate_recommendation_staged_pools': (
        'CREATE TRIGGER validate_recommendation_staged_pools\n'
        '        BEFORE UPDATE OF staged_pool_ids ON recommendation_generations\n'
        '        WHEN NEW.staged_pool_ids<>OLD.staged_pool_ids\n'
        '        BEGIN\n'
        "            SELECT RAISE(ABORT,'Recommendation pool requires an active build')\n"
        "            WHERE NEW.staged_pool_ids<>'[]' AND (NEW.build_owner IS NULL OR NEW.status='published');\n"
        "            SELECT RAISE(ABORT,'Invalid staged recommendation pool')\n"
        '            FROM json_each(NEW.staged_pool_ids) AS proposed\n'
        '            LEFT JOIN recommendation_pools p ON p.id=proposed.value\n'
        "            WHERE proposed.type<>'integer' OR p.id IS NULL OR p.retiring=1;\n"
        "            SELECT RAISE(ABORT,'Recommendation pool is leased by another build')\n"
        '            FROM json_each(NEW.staged_pool_ids) AS proposed\n'
        '            JOIN recommendation_pools p ON p.id=proposed.value\n'
        '            WHERE p.complete=0 AND EXISTS(SELECT build.id FROM recommendation_generations build '
        'INDEXED BY ix_recommendation_generations_staged_pools,json_each(build.staged_pool_ids) claim '
        "WHERE build.staged_pool_ids<>'[]' AND claim.value=proposed.value AND build.id<>NEW.id);\n"
        '        END'
    ),
}


def predecessor(statements):
    """Restore leased publication columns, indexes and triggers before C298."""
    result = []
    for sql in statements:
        name = _OBJECT.match(sql).group(1)
        if name == 'uq_recommendation_sealed_pool_digest':
            continue
        if name == 'recommendation_generations':
            sql = OLD_GENERATIONS_TABLE
        elif name == 'recommendation_pools':
            sql = OLD_POOLS_TABLE
        elif name in OLD_TRIGGERS:
            sql = OLD_TRIGGERS[name]
        result.append(sql)
    result.extend(OLD_INDEXES)
    for name in DROPPED_TRIGGERS:
        result.append(OLD_TRIGGERS[name])
    return tuple(result)


def _all_triggers(conn):
    return conn.execute(
        "SELECT name, sql FROM main.sqlite_schema WHERE type='trigger' AND sql IS NOT NULL ORDER BY name"
    ).fetchall()


def _sequence(conn, table):
    if not conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        return None
    row = conn.execute('SELECT seq FROM sqlite_sequence WHERE name=?', (table,)).fetchone()
    return row[0] if row is not None else None


def _restore_sequence(conn, table, seq):
    if seq is None:
        return
    if not conn.execute("SELECT 1 FROM main.sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        return
    row = conn.execute('SELECT seq FROM sqlite_sequence WHERE name=?', (table,)).fetchone()
    if row is None:
        conn.execute('INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)', (table, seq))
    elif row[0] < seq:
        conn.execute('UPDATE sqlite_sequence SET seq=? WHERE name=?', (seq, table))


def install(conn, _context):
    triggers = _all_triggers(conn)
    preserved_triggers = [
        sql for name, sql in triggers
        if name not in DROPPED_TRIGGERS and name not in NEW_TRIGGERS
    ]
    gen_seq = _sequence(conn, 'recommendation_generations')
    pool_seq = _sequence(conn, 'recommendation_pools')

    # Drop triggers before rebuilding so ALTER TABLE RENAME does not re-parse cross-table triggers mid-swap.
    for name, _sql in triggers:
        conn.execute(f'DROP TRIGGER "{name}"')

    # 1. Rebuild recommendation_generations without lease/staged-pool columns or 'ready' status.
    conn.execute(NEW_GENERATIONS_TABLE.replace(
        'CREATE TABLE recommendation_generations (',
        'CREATE TABLE recommendation_generations_next (', 1))
    cols = ','.join(GENERATION_COLUMNS)
    select_cols = ','.join(
        "CASE WHEN status='ready' THEN 'building' ELSE status END" if col == 'status' else col
        for col in GENERATION_COLUMNS
    )
    conn.execute(f'INSERT INTO recommendation_generations_next ({cols}) SELECT {select_cols} FROM recommendation_generations')
    conn.execute('DROP TABLE recommendation_generations')
    conn.execute('ALTER TABLE recommendation_generations_next RENAME TO recommendation_generations')
    _restore_sequence(conn, 'recommendation_generations', gen_seq)
    conn.execute(EVIDENCE_ROOTS_INDEX)

    # 2. Rebuild recommendation_pools with a partial unique index on sealed live pools only.
    conn.execute(NEW_POOLS_TABLE.replace(
        'CREATE TABLE recommendation_pools (',
        'CREATE TABLE recommendation_pools_next (', 1))
    pool_cols = ','.join(POOL_COLUMNS)
    conn.execute(f'INSERT INTO recommendation_pools_next ({pool_cols}) SELECT {pool_cols} FROM recommendation_pools')
    conn.execute('DROP TABLE recommendation_pools')
    conn.execute('ALTER TABLE recommendation_pools_next RENAME TO recommendation_pools')
    _restore_sequence(conn, 'recommendation_pools', pool_seq)
    conn.execute(SEALED_POOL_INDEX)

    # 3. Recreate preserved triggers and install updated triggers.
    for sql in preserved_triggers:
        conn.execute(sql)
    for sql in NEW_TRIGGERS.values():
        conn.execute(sql)

    if conn.execute('PRAGMA foreign_key_check').fetchone():
        raise MigrationError('Simplifying recommendation publication left an invalid foreign key')


def validate(conn):
    gen_cols = {row[1] for row in conn.execute('PRAGMA table_info(recommendation_generations)')}
    remaining = [col for col in DROPPED_COLUMNS if col in gen_cols]
    if remaining:
        raise MigrationError(f'Retired column remains on recommendation_generations: {remaining[0]}')
    if definitions(conn, DROPPED_INDEXES):
        raise MigrationError('Retired recommendation publication index remains')
    if definitions(conn, DROPPED_TRIGGERS):
        raise MigrationError('Retired recommendation publication trigger remains')
    if not gen_cols and conn.execute("SELECT 1 FROM schema_changes WHERE name='current_recommendation_lists'").fetchone():
        return
    if set(ADDED_INDEXES) != definitions(conn, ADDED_INDEXES).keys():
        raise MigrationError('Required sealed recommendation pool unique index is missing')
    if conn.execute("SELECT 1 FROM recommendation_generations WHERE status='ready' LIMIT 1").fetchone():
        raise MigrationError('Retired ready status remains on recommendation_generations')
