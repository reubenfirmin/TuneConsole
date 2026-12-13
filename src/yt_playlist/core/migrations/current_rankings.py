"""Keep one editable list per selection and retire whole-catalog publications."""
from .. import recommendation_content
from ..schema_contract import MigrationError
from ...repos.state_document_files import PREPARATION

NAME = 'current_recommendation_lists'

# Exact installed declarations used only when validating pre-upgrade databases.
_OLD = (
    """CREATE TABLE "recommendation_generations" (id INTEGER PRIMARY KEY AUTOINCREMENT,external_key TEXT NOT NULL UNIQUE CHECK(length(external_key)>0),output_digest TEXT NOT NULL CHECK(length(output_digest)=64 AND output_digest NOT GLOB '*[^0-9a-f]*'),bundle_required INTEGER NOT NULL DEFAULT 0 CHECK(typeof(bundle_required)='integer' AND bundle_required IN (0,1)),input_revision INTEGER CHECK(input_revision IS NULL OR (typeof(input_revision)='integer' AND input_revision>=0)),revision_reason TEXT CHECK(revision_reason='legacy_not_recorded'),status TEXT NOT NULL DEFAULT 'building' CHECK(status IN ('building','published','retiring')),created_at REAL NOT NULL CHECK(typeof(created_at) IN ('real','integer') AND abs(created_at)<=1.7976931348623157e308),published_at REAL CHECK(published_at IS NULL OR (typeof(published_at) IN ('real','integer') AND abs(published_at)<=1.7976931348623157e308)), presence INTEGER CHECK(presence BETWEEN 0 AND 2047), comfort_pool INTEGER CHECK(typeof(comfort_pool)='integer' AND comfort_pool>=0 OR comfort_pool IS NULL), year_low INTEGER CHECK(typeof(year_low)='integer' OR year_low IS NULL), year_high INTEGER CHECK(year_high IS NULL AND year_low IS NULL OR typeof(year_high)='integer' AND year_low IS NOT NULL AND year_low<=year_high), full_pools INTEGER CHECK(full_pools IN (0,1)), unmodeled INTEGER CHECK(unmodeled IN (0,1)), musical_generation TEXT, radio_generation TEXT, radio_space TEXT, intensity_version INTEGER CHECK(typeof(intensity_version)='integer' AND intensity_version>=0 OR intensity_version IS NULL), radio_profile_version TEXT, vibe_version TEXT, vibe_profile_version TEXT, clicked_lane TEXT CHECK(clicked_lane IN ('wheelhouse','explore','comfort','temporal')), clicked_epoch INTEGER CHECK(clicked_epoch IS NULL OR (typeof(clicked_epoch)='integer' AND clicked_epoch>=0)), clicked_built_at REAL CHECK(abs(clicked_built_at)<=1.7976931348623157e308), evidence_roots TEXT NOT NULL DEFAULT '[]' CHECK(json_type(evidence_roots)='array' AND (evidence_roots='[]' OR status='published')),CHECK((input_revision IS NOT NULL AND revision_reason IS NULL) OR (input_revision IS NULL AND revision_reason IS NOT NULL)),CHECK((status='building' AND published_at IS NULL) OR status='retiring' OR (status='published' AND published_at IS NOT NULL)))""",
    """CREATE TABLE "recommendation_pools" (id INTEGER PRIMARY KEY AUTOINCREMENT,pool_key TEXT NOT NULL CHECK(length(pool_key)>0),input_fingerprint TEXT NOT NULL CHECK(length(input_fingerprint)=64 AND input_fingerprint NOT GLOB '*[^0-9a-f]*'),content_digest TEXT NOT NULL CHECK(length(content_digest)=64 AND content_digest NOT GLOB '*[^0-9a-f]*'),purpose TEXT NOT NULL CHECK(purpose IN ('card','radio','ppr','vibe','temporal','fresh')),eligible_count INTEGER NOT NULL CHECK(typeof(eligible_count)='integer' AND eligible_count>=0),complete INTEGER NOT NULL DEFAULT 0 CHECK(typeof(complete)='integer' AND complete IN (0,1)), retiring INTEGER NOT NULL DEFAULT 0 CHECK(retiring IN (0,1)), live INTEGER NOT NULL DEFAULT 0 CHECK(live IN (0,1)))""",
    """CREATE TABLE recommendation_generation_surfaces (generation_id INTEGER NOT NULL REFERENCES recommendation_generations(id),surface TEXT NOT NULL CHECK(length(surface)>0),pool_count INTEGER NOT NULL CHECK(typeof(pool_count)='integer' AND pool_count>=0),output_count INTEGER NOT NULL CHECK(typeof(output_count)='integer' AND output_count>=0), selected INTEGER NOT NULL DEFAULT 0 CHECK(selected IN (0,1)),PRIMARY KEY(generation_id,surface)) WITHOUT ROWID""",
    """CREATE TABLE recommendation_surface_pools (generation_id INTEGER NOT NULL,surface TEXT NOT NULL,mode_key TEXT NOT NULL,purpose TEXT NOT NULL CHECK(length(purpose)>0),pool_id INTEGER NOT NULL REFERENCES recommendation_pools(id),PRIMARY KEY(generation_id,surface,mode_key,purpose),FOREIGN KEY(generation_id,surface) REFERENCES recommendation_generation_surfaces(generation_id,surface)) WITHOUT ROWID""",
    """CREATE VIEW recommendation_chunks AS SELECT chunk_id AS id,chunk_generation_id AS generation_id,
        json_extract(owner_id,'$[2]') AS surface,json_extract(owner_id,'$[3]') AS chunk_key,chunk_filename AS filename,content_digest,byte_size,1 AS format_version,
        chunk_built_at AS built_at,chunk_expires_at AS expires_at,chunk_pool_id AS pool_id,
        chunk_first_rank AS first_rank,chunk_last_rank AS last_rank FROM collection_file_writes WHERE chunk_id IS NOT NULL""",
    """CREATE INDEX ix_recommendation_chunk_receipt_path ON collection_file_writes(chunk_filename) WHERE chunk_id IS NOT NULL""",
    """CREATE INDEX ix_recommendation_chunk_receipt_pool_fk ON collection_file_writes(chunk_pool_id) WHERE chunk_pool_id IS NOT NULL""",
    """CREATE INDEX ix_recommendation_generations_evidence_roots ON recommendation_generations(id) WHERE evidence_roots<>'[]'""",
    """CREATE INDEX ix_recommendation_surface_pool ON recommendation_surface_pools(pool_id,generation_id)""",
    """CREATE UNIQUE INDEX uq_recommendation_chunk_receipt_id ON collection_file_writes(chunk_id) WHERE chunk_id IS NOT NULL""",
    """CREATE UNIQUE INDEX uq_recommendation_chunk_receipt_key ON collection_file_writes(chunk_generation_id,json_extract(owner_id,'$[2]'),json_extract(owner_id,'$[3]')) WHERE chunk_id IS NOT NULL""",
    """CREATE UNIQUE INDEX uq_recommendation_chunk_receipt_rank ON collection_file_writes(chunk_generation_id,json_extract(owner_id,'$[2]'),chunk_pool_id,chunk_first_rank) WHERE chunk_id IS NOT NULL AND chunk_pool_id IS NOT NULL""",
    """CREATE UNIQUE INDEX uq_recommendation_sealed_pool_digest ON recommendation_pools(content_digest) WHERE complete=1 AND retiring=0 AND live=0""",
    """CREATE UNIQUE INDEX uq_recommendation_selected_surface ON recommendation_generation_surfaces(surface) WHERE selected=1""",
)
_CHUNKS = """chunk_id INTEGER,chunk_generation_id INTEGER REFERENCES recommendation_generations(id),chunk_filename TEXT,chunk_built_at REAL,chunk_expires_at REAL,chunk_pool_id INTEGER REFERENCES recommendation_pools(id),chunk_first_rank INTEGER,chunk_last_rank INTEGER CHECK(
      CASE WHEN chunk_id IS NULL THEN chunk_id IS NULL AND chunk_generation_id IS NULL AND chunk_filename IS NULL AND chunk_built_at IS NULL AND chunk_expires_at IS NULL AND chunk_pool_id IS NULL AND chunk_first_rank IS NULL AND chunk_last_rank IS NULL ELSE COALESCE(
        typeof(chunk_id)='integer' AND chunk_id>0 AND chunk_generation_id IS NOT NULL AND length(chunk_filename)>0
        AND kind IN ('recommendation-output','prepared-output') AND file_status='ready'
        AND owner_id->>1='prepared_outputs' AND typeof(json_extract(owner_id,'$[2]'))='text' AND typeof(json_extract(owner_id,'$[3]'))='text'
        AND byte_size BETWEEN 1 AND 1048576 AND typeof(chunk_built_at) IN ('real','integer')
        AND abs(chunk_built_at)<=1.7976931348623157e308 AND (chunk_expires_at IS NULL OR
            typeof(chunk_expires_at) IN ('real','integer') AND abs(chunk_expires_at)<=1.7976931348623157e308)
        AND (chunk_pool_id IS NULL AND chunk_first_rank IS NULL AND chunk_last_rank IS NULL OR
            chunk_pool_id IS NOT NULL AND typeof(chunk_first_rank)='integer' AND chunk_first_rank>=0
            AND typeof(chunk_last_rank)='integer' AND chunk_last_rank>=chunk_first_rank),0) END),"""
_DETACHED = 'ix_collection_file_writes_detached_rec'


def predecessor(statements):
    result = list(_OLD[:4])
    for sql in statements:
        if sql.startswith(('CREATE TABLE "recommendation_pools" ', 'CREATE UNIQUE INDEX uq_current_list ')):
            continue
        if sql.startswith('CREATE TABLE "collection_file_writes" '):
            sql = sql.replace('playback_account_id INTEGER,', _CHUNKS + 'playback_account_id INTEGER,')
        if sql.startswith('CREATE INDEX ' + _DETACHED + ' '):
            sql = sql.replace('AND display_key IS NULL', 'AND chunk_id IS NULL AND display_key IS NULL')
        result.append(sql)
    return (*result, *_OLD[4:])


def _preserve_menus(conn):
    if not PREPARATION.read(conn, 'vibe-readiness:current'):
        row = conn.execute("""SELECT filename,content_digest,byte_size,c.surface FROM recommendation_chunks c
            WHERE chunk_key='ranking-evidence' AND c.surface IN ('home','radio') AND EXISTS (
              SELECT 1 FROM recommendation_generation_surfaces h WHERE h.selected=1
              AND h.surface LIKE 'vibe:%' AND h.generation_id=c.generation_id)
            ORDER BY c.generation_id DESC LIMIT 1""").fetchone()
        if row:
            data = recommendation_content.read(*row[:3], surface=row[3], chunk_key='ranking-evidence')
            if data.get('vibe_readiness'):
                PREPARATION.write(conn, 'vibe-readiness:current', data['vibe_readiness'])
    for identity, lane, epoch, selected in conn.execute("""SELECT g.id,g.clicked_lane,g.clicked_epoch,h.selected
            FROM recommendation_generations g LEFT JOIN recommendation_generation_surfaces h
            ON h.generation_id=g.id AND h.surface='home_pool:'||g.clicked_lane
            WHERE g.clicked_lane IS NOT NULL""").fetchall():
        name = f'clicked:{identity}'
        if selected:
            filters = PREPARATION.read(conn, name)
            if filters is None:
                raise MigrationError('Missing selected mix filters')
            PREPARATION.write(conn, 'clicked:' + lane, dict(filters, lane=lane, epoch=epoch))
        PREPARATION.clear(conn, name)


def _lists(conn):
    conn.execute('DROP INDEX uq_recommendation_sealed_pool_digest')
    conn.execute("ALTER TABLE recommendation_pools ADD COLUMN surface TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE recommendation_pools ADD COLUMN mode_key TEXT NOT NULL DEFAULT ''")
    conn.execute('ALTER TABLE recommendation_pools ADD COLUMN year_low INTEGER')
    conn.execute('ALTER TABLE recommendation_pools ADD COLUMN year_high INTEGER')
    rows = conn.execute("""SELECT m.pool_id,m.surface,m.mode_key,m.purpose,g.year_low,g.year_high,
                                  g.intensity_version,p.live
        FROM recommendation_surface_pools m JOIN recommendation_generation_surfaces h USING(generation_id,surface)
        JOIN recommendation_generations g ON g.id=m.generation_id JOIN recommendation_pools p ON p.id=m.pool_id
        WHERE h.selected=1 AND (m.surface NOT LIKE 'vibe:%' OR m.mode_key='')
          AND NOT (m.surface='radio' AND m.purpose='scores')
        ORDER BY m.pool_id,m.surface,m.mode_key,m.purpose""").fetchall()
    # A single immutable pool could be shared by several slots. Separate them
    # before allowing a recording to move in one list independently.
    seen = set()
    for pool, surface, mode, lane, low, high, intensity, live in rows:
        target = pool
        if pool in seen:
            target = conn.execute("""INSERT INTO recommendation_pools
                (pool_key,input_fingerprint,content_digest,purpose,eligible_count,live)
                SELECT pool_key,input_fingerprint,content_digest,purpose,eligible_count,1
                FROM recommendation_pools WHERE id=?""", (pool,)).lastrowid
            conn.execute("""INSERT INTO recommendation_candidates
                SELECT ?,recording_id,raw_key,order_key,score,intensity_band,genre_key,reason,lane,evaluated_at
                FROM recommendation_candidates WHERE pool_id=?""", (target, pool))
            missing = PREPARATION.read(conn, f'unresolved:{pool}')
            if missing:
                PREPARATION.write(conn, f'unresolved:{target}', missing)
        seen.add(pool)
        if (surface, mode, lane) != ('home', 'all', 'explore'):
            low = high = None
        conn.execute("""UPDATE recommendation_pools SET surface=?,mode_key=?,pool_key=?,year_low=?,year_high=?
            WHERE id=?""", (surface, mode, lane, low, high, target))
        if lane == 'membership' and not live and intensity != 4:
            conn.execute('UPDATE recommendation_candidates SET intensity_band=NULL,genre_key=NULL WHERE pool_id=?',
                         (target,))
    # Fold the old genre reserves into the searchable list. Keep the order
    # of the original menu, then append any additional genre-only recordings.
    conn.execute("""INSERT INTO recommendation_candidates
        SELECT dest.id,c.recording_id,NULL,1000000+c.order_key,c.score,NULL,NULL,c.reason,c.lane,c.evaluated_at
        FROM recommendation_surface_pools m JOIN recommendation_generation_surfaces h USING(generation_id,surface)
        JOIN recommendation_pools dest ON dest.surface=m.surface AND dest.mode_key='' AND dest.pool_key=m.purpose
        JOIN recommendation_candidates c ON c.pool_id=m.pool_id
        WHERE h.selected=1 AND h.surface LIKE 'vibe:%' AND m.mode_key<>'' AND c.recording_id IS NOT NULL
        ON CONFLICT(pool_id,recording_id) DO NOTHING""")
    conn.execute("DELETE FROM recommendation_candidates WHERE pool_id IN (SELECT id FROM recommendation_pools WHERE surface='')")
    conn.execute('DROP TABLE recommendation_surface_pools')
    conn.execute('DROP TABLE recommendation_generation_surfaces')
    conn.execute('DROP TABLE recommendation_generations')
    conn.execute("DELETE FROM recommendation_pools WHERE surface=''")
    conn.execute("""DELETE FROM collection_file_writes WHERE kind='recommendation-preparation'
        AND owner_id GLOB 'unresolved:*' AND NOT EXISTS (
            SELECT 1 FROM recommendation_pools WHERE id=CAST(substr(owner_id,12) AS INTEGER))""")
    conn.execute("""UPDATE recommendation_pools SET eligible_count=(
        SELECT count(*) FROM recommendation_candidates WHERE pool_id=recommendation_pools.id)""")
    for column in ('live', 'retiring', 'complete', 'content_digest', 'input_fingerprint'):
        conn.execute('ALTER TABLE recommendation_pools DROP COLUMN ' + column)
    conn.execute('CREATE UNIQUE INDEX uq_current_list ON recommendation_pools(surface,mode_key,pool_key)')


def install(conn, _context):
    _preserve_menus(conn)
    conn.execute('DROP VIEW recommendation_chunks')
    conn.execute('DELETE FROM collection_file_writes WHERE chunk_id IS NOT NULL AND display_key IS NULL')
    for name, in conn.execute("""SELECT name FROM sqlite_schema WHERE type='index'
            AND name GLOB '*_recommendation_chunk_receipt_*'""").fetchall():
        conn.execute('DROP INDEX "' + name.replace('"', '""') + '"')
    conn.execute('DROP INDEX ' + _DETACHED)
    for column in ('chunk_last_rank', 'chunk_first_rank', 'chunk_pool_id', 'chunk_expires_at',
                   'chunk_built_at', 'chunk_filename', 'chunk_generation_id', 'chunk_id'):
        conn.execute('ALTER TABLE collection_file_writes DROP COLUMN ' + column)
    conn.execute('CREATE INDEX ' + _DETACHED + " ON collection_file_writes(file_address) "
                 "WHERE kind='recommendation-output' AND file_status='ready' AND display_key IS NULL")
    _lists(conn)
    conn.execute("""DELETE FROM settings WHERE key IN ('rec_candidate_preferences','rec_candidates_expire_at',
        'rec_candidates_checked_at','rec_candidates_checked_group','recommendation_chunk_id_high_water')""")


def validate(conn):
    if conn.execute("""SELECT 1 FROM sqlite_schema WHERE name IN ('recommendation_generations',
            'recommendation_generation_surfaces','recommendation_surface_pools','recommendation_chunks')""").fetchone():
        raise MigrationError('Whole-library recommendation storage remains')
    conn.execute('SELECT surface,mode_key,pool_key,year_low,year_high FROM recommendation_pools LIMIT 0')
