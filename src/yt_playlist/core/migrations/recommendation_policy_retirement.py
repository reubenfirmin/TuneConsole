"""Retire recommendation-policy identities while keeping served selection facts."""
from ..schema_contract import MigrationError


NAME = 'retire_recommendation_policy_versions'
IMPRESSION_OLD_COLUMNS = frozenset({
    'model_version', 'primary_policy_version', 'primary_historical_version',
    'primary_policy_reason', 'pool_policy_version', 'pool_historical_version',
    'pool_policy_reason',
})
IMPRESSION_COLUMNS = (
    'id', 'request_id', 'surface', 'lane', 'mode_id', 'identity_key', 'rank',
    'score', 'provenance', 'served_at', 'recording_id', 'raw_identity_key',
    'policy_kind', 'ranker', 'video_id', 'artist', 'genre', 'ownership',
    'last_played', 'has_last_played', 'has_coverage', 'genre_covered',
    'year_covered', 'audio_covered', 'comparison_id', 'cluster', 'cohort',
    'controlled', 'propensity', 'legacy_policy', 'has_experiment',
    'diagnostic_expired',
)
IMPRESSION_REPLACEMENT = '''CREATE TABLE rec_served_impressions_replacement (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    surface TEXT NOT NULL,
    lane TEXT NOT NULL,
    mode_id INTEGER,
    identity_key TEXT NOT NULL,
    rank INTEGER NOT NULL,
    score REAL,
    provenance TEXT NOT NULL,
    served_at REAL NOT NULL,
    recording_id INTEGER REFERENCES recordings(id),
    raw_identity_key TEXT,
    policy_kind TEXT,
    ranker TEXT,
    video_id TEXT,
    artist TEXT,
    genre TEXT,
    ownership TEXT,
    last_played REAL,
    has_last_played INTEGER CHECK(has_last_played IN (0,1)),
    has_coverage INTEGER CHECK(has_coverage IN (0,1)),
    genre_covered INTEGER CHECK(genre_covered IN (0,1)),
    year_covered INTEGER CHECK(year_covered IN (0,1)),
    audio_covered INTEGER CHECK(audio_covered IN (0,1)),
    comparison_id TEXT,
    cluster TEXT,
    cohort TEXT,
    controlled INTEGER CHECK(controlled IN (0,1)),
    propensity REAL,
    legacy_policy INTEGER CHECK(legacy_policy IN (0,1)),
    has_experiment INTEGER CHECK(has_experiment IN (0,1)),
    diagnostic_expired INTEGER NOT NULL DEFAULT 0 CHECK(diagnostic_expired IN (0,1)),
    UNIQUE(request_id,surface,rank),
    CONSTRAINT ck_rec_served_impressions_rank CHECK(typeof(rank)='integer' AND rank>=0),
    CONSTRAINT ck_rec_served_impressions_score CHECK(score IS NULL OR
        (typeof(score) IN ('integer','real') AND abs(score)<=1.7976931348623157e308)),
    CONSTRAINT ck_rec_served_impressions_served_at CHECK(
        typeof(served_at) IN ('integer','real') AND abs(served_at)<=1.7976931348623157e308)
)'''
OLD_GUARDS = (
    'complete_radio_sessions_policy_insert', 'complete_radio_sessions_policy_update',
    'complete_recommendation_pool_selection', 'home_retains_recommendation_policies',
    'immutable_recommendation_generation', 'immutable_recommendation_pool',
    'recommendation_policies_immutable', 'recommendation_policy_base_immutable',
    'recommendation_policy_base_required', 'recommendation_policy_base_retained',
    'retained_radio_policy_delete', 'retained_radio_policy_update',
    'retained_policy_archive_delete',
)
GENERATION_GUARD = '''CREATE TRIGGER immutable_recommendation_generation
    BEFORE UPDATE OF id,external_key,output_digest,bundle_required,input_revision,
                     revision_reason,created_at ON recommendation_generations
    BEGIN SELECT RAISE(ABORT,'Recommendation generation inputs are immutable'); END'''
POOL_GUARD = '''CREATE TRIGGER immutable_recommendation_pool
    BEFORE UPDATE OF id,pool_key,input_fingerprint,content_digest,purpose,eligible_count
    ON recommendation_pools
    BEGIN SELECT RAISE(ABORT,'Recommendation pool content is immutable'); END'''
SELECTION_GUARD = '''CREATE TRIGGER complete_recommendation_pool_selection
    BEFORE INSERT ON recommendation_surface_pools
    WHEN NOT EXISTS(SELECT 1 FROM recommendation_pools p
                    JOIN recommendation_generations g ON g.id=NEW.generation_id
                    WHERE p.id=NEW.pool_id AND p.complete=1 AND p.retiring=0)
    BEGIN SELECT RAISE(ABORT,'Recommendation pool is incomplete or retiring'); END'''


def _replace_impressions(conn):
    """Copy the retained fact columns once; archive links do not teach choices."""
    old_columns = {row[1] for row in conn.execute('PRAGMA table_info(rec_served_impressions)')}
    if old_columns != set(IMPRESSION_COLUMNS) | IMPRESSION_OLD_COLUMNS:
        raise MigrationError('Unexpected served-impression schema before policy retirement')
    # SQLite cannot drop these columns individually: the two role CHECKs
    # reference sibling columns. Keep unrelated indexes and triggers verbatim.
    retained = [sql for kind, sql in conn.execute('''SELECT type,sql FROM sqlite_schema
        WHERE tbl_name='rec_served_impressions' AND type IN ('index','trigger')
          AND sql IS NOT NULL ORDER BY type,name''')
        if not any(column in sql for column in IMPRESSION_OLD_COLUMNS)]
    next_id = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='rec_served_impressions'").fetchone()
    conn.execute(IMPRESSION_REPLACEMENT)
    columns = ','.join(IMPRESSION_COLUMNS)
    conn.execute(f'INSERT INTO rec_served_impressions_replacement({columns}) '
                 f'SELECT {columns} FROM rec_served_impressions')
    conn.execute('DROP TABLE rec_served_impressions')
    conn.execute('ALTER TABLE rec_served_impressions_replacement RENAME TO rec_served_impressions')
    # Reserved IDs can be above the largest retained row. Keep that high-water
    # mark so later impressions cannot reuse an old diagnostic file identity.
    if next_id is not None:
        conn.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='rec_served_impressions'",
                     (next_id[0],))
    for sql in retained:
        conn.execute(sql)


def install(conn, _context):
    for name in OLD_GUARDS:
        conn.execute(f'DROP TRIGGER IF EXISTS {name}')
    _replace_impressions(conn)
    for name in ('ix_recommendation_generation_policy', 'ix_recommendation_pool_policy',
                 'ix_recommendation_surface_revalidated_policy', 'ix_archived_policy_expiry'):
        conn.execute(f'DROP INDEX IF EXISTS {name}')
    for name in ('recommendation_policy_archive_refs', 'recommendation_policy_body_refs'):
        conn.execute(f'DROP VIEW IF EXISTS {name}')
    conn.execute('ALTER TABLE recommendation_generations DROP COLUMN policy_version')
    conn.execute('ALTER TABLE recommendation_pools DROP COLUMN policy_version')
    conn.execute('ALTER TABLE recommendation_surface_pools DROP COLUMN revalidated_policy_version')
    conn.execute('ALTER TABLE radio_sessions DROP COLUMN policy_roots')
    conn.execute('DROP TABLE recommendation_policies')
    for sql in (GENERATION_GUARD, POOL_GUARD, SELECTION_GUARD):
        conn.execute(sql)
    conn.execute("DELETE FROM settings WHERE key GLOB 'recommendation_policy_archive:*' "
                 "OR key GLOB 'recommendation_policy_body:*' "
                 "OR key IN ('policy_history_publication','policy_history_last_file')")
    conn.execute("UPDATE settings SET value=json_remove(value,'$.policy_roots') "
                 "WHERE (key='radio_seed_reference' OR key GLOB 'prepared_home:*') "
                 "AND json_valid(value) AND json_type(value,'$.policy_roots') IS NOT NULL")
    # Check the conversion before its transaction and ledger entry commit.
    # validate() also runs on completed-schema startup; it must not scan all data.
    if conn.execute('PRAGMA foreign_key_check').fetchone():
        raise MigrationError('Served-impression policy retirement has an invalid foreign key')


def validate(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(rec_served_impressions)')}
    if columns not in (set(IMPRESSION_COLUMNS), set(IMPRESSION_COLUMNS) - {'provenance'}):
        raise MigrationError('Served-impression facts retain policy version columns')
    for table, removed in (
        ('recommendation_generations', 'policy_version'),
        ('recommendation_pools', 'policy_version'),
        ('recommendation_surface_pools', 'revalidated_policy_version'),
        ('radio_sessions', 'policy_roots'),
    ):
        if removed in {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}:
            raise MigrationError(f'{table} retains retired recommendation policy storage')
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name IN "
                    "('recommendation_policies','recommendation_policy_archive_refs',"
                    "'recommendation_policy_body_refs') LIMIT 1").fetchone():
        raise MigrationError('Recommendation policy archive storage remains')
    if conn.execute('''SELECT 1 FROM sqlite_schema
        WHERE type IN ('table','view','trigger') AND (
            sql LIKE '%recommendation_policies%' OR
            sql LIKE '%revalidated_policy_version%' OR
            sql LIKE '%policy_roots%') LIMIT 1''').fetchone():
        raise MigrationError('A database object still depends on retired policy storage')
    if conn.execute("SELECT 1 FROM settings WHERE key GLOB 'recommendation_policy_archive:*' "
                    "OR key GLOB 'recommendation_policy_body:*' LIMIT 1").fetchone():
        raise MigrationError('Historical recommendation policy settings remain')
