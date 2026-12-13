"""Keep captured menu facts and move generated explanations onto their recordings."""
from .. import destination_schema, recommendation_content
from ..schema_contract import MigrationError
from ...repos.state_document_files import PREPARATION

NAME = 'individual_recommendation_rankings'


def predecessor(statements):
    previous = ('CREATE TABLE "mix_choice_descriptors" ', 'CREATE TABLE mix_choice_menus ',
                'CREATE TABLE "recommendation_candidates" ', 'CREATE VIEW resolved_recommendation_candidates ',
                'CREATE INDEX ix_recommendation_radio_')
    added = ('CREATE TABLE mix_choice_', 'CREATE INDEX ix_mix_choice_', 'CREATE TABLE recommendation_candidates ',
             'CREATE INDEX ix_candidate_order ', 'CREATE UNIQUE INDEX uq_candidate_raw_key ')
    result = [sql for sql in destination_schema.release_definition()['statements'] if sql.startswith(previous)]
    for sql in statements:
        if sql.startswith(previous + added):
            continue
        if sql.startswith('CREATE TABLE "recommendation_pools" '):
            sql = sql.replace(', live INTEGER NOT NULL DEFAULT 0 CHECK(live IN (0,1))', '')
        if sql.startswith('CREATE UNIQUE INDEX uq_recommendation_sealed_pool_digest '):
            sql = sql.removesuffix(' AND live=0')
        result.append(sql)
    return tuple(result)


def _menus(conn):
    conn.execute('ALTER TABLE mix_choice_descriptors RENAME TO old_descriptors')
    conn.execute('''CREATE TABLE mix_choice_descriptors (
        id INTEGER PRIMARY KEY,intent TEXT NOT NULL,label TEXT NOT NULL,note TEXT NOT NULL)''')
    conn.execute('CREATE INDEX ix_mix_choice_text ON mix_choice_descriptors(intent,label,note)')
    conn.execute('INSERT INTO mix_choice_descriptors SELECT id,intent,label,note FROM old_descriptors')
    conn.execute('''CREATE TABLE mix_choice_descriptor_genres (
        descriptor_id INTEGER NOT NULL REFERENCES mix_choice_descriptors(id) ON DELETE CASCADE,
        genre TEXT NOT NULL CHECK(length(genre)>0),PRIMARY KEY(descriptor_id,genre)) WITHOUT ROWID''')
    conn.execute('''INSERT INTO mix_choice_descriptor_genres
        SELECT d.id,g.value FROM old_descriptors d,json_each(d.genres_json) g''')
    conn.execute('DROP TABLE old_descriptors')
    conn.execute('''CREATE TABLE mix_choice_options (
        opportunity_id TEXT NOT NULL REFERENCES mix_choice_menus(opportunity_id) ON DELETE CASCADE,
        position INTEGER NOT NULL CHECK(position>0),option_id TEXT NOT NULL,
        descriptor_id INTEGER NOT NULL REFERENCES mix_choice_descriptors(id),
        genres_complete INTEGER NOT NULL CHECK(genres_complete IN (0,1)),
        origin TEXT NOT NULL CHECK(origin IN ('rendered','legacy_tracks')),
        PRIMARY KEY(opportunity_id,position), UNIQUE(opportunity_id,option_id)) WITHOUT ROWID''')
    conn.execute('CREATE INDEX ix_mix_choice_descriptor ON mix_choice_options(descriptor_id)')
    conn.execute('''INSERT INTO mix_choice_options
        SELECT m.opportunity_id,o.value->>1,o.value->>0,o.value->>2,o.value->>3,o.value->>4
        FROM mix_choice_menus m,json_each(m.options) o''')
    conn.execute('ALTER TABLE mix_choice_menus DROP COLUMN options')


def _rankings(conn):
    conn.execute('ALTER TABLE recommendation_pools ADD COLUMN live INTEGER NOT NULL DEFAULT 0 CHECK(live IN (0,1))')
    conn.execute('DROP INDEX uq_recommendation_sealed_pool_digest')
    conn.execute('CREATE UNIQUE INDEX uq_recommendation_sealed_pool_digest ON recommendation_pools(content_digest) '
                 'WHERE complete=1 AND retiring=0 AND live=0')
    conn.execute('DROP VIEW resolved_recommendation_candidates')
    conn.execute('ALTER TABLE recommendation_candidates RENAME TO old_candidates')
    # SQLite permits multiple NULLs in a unique index. Unresolved historical
    # entries have only a raw key and occupy their original place in the list.
    conn.execute('''CREATE TABLE recommendation_candidates (
        pool_id INTEGER NOT NULL REFERENCES recommendation_pools(id),
        recording_id INTEGER REFERENCES recordings(id),raw_key TEXT CHECK(length(raw_key)>0),
        order_key REAL NOT NULL CHECK(typeof(order_key)='real' AND abs(order_key)<=1.7976931348623157e308),
        score REAL CHECK(score IS NULL OR (typeof(score)='real' AND abs(score)<=1.7976931348623157e308)),
        intensity_band INTEGER CHECK(intensity_band IS NULL OR (typeof(intensity_band)='integer' AND intensity_band BETWEEN 0 AND 50)),
        genre_key TEXT CHECK((intensity_band IS NULL)=(genre_key IS NULL)),
        reason TEXT,lane TEXT,evaluated_at REAL,
        CHECK((recording_id IS NULL)<>(raw_key IS NULL)),
        UNIQUE(pool_id,recording_id))''')
    conn.execute('''INSERT INTO recommendation_candidates
        (pool_id,recording_id,raw_key,order_key,score,intensity_band,genre_key,evaluated_at)
        SELECT c.pool_id,c.recording_id,c.raw_key,c.rank,c.score,c.intensity_band,c.genre_key,
            (SELECT min(g.created_at) FROM recommendation_surface_pools m
             JOIN recommendation_generations g ON g.id=m.generation_id WHERE m.pool_id=c.pool_id)
        FROM old_candidates c''')
    conn.execute('DROP TABLE old_candidates')
    conn.execute('CREATE UNIQUE INDEX uq_candidate_raw_key ON recommendation_candidates(pool_id,raw_key) '
                 'WHERE raw_key IS NOT NULL')
    conn.execute('CREATE INDEX ix_candidate_order ON recommendation_candidates(pool_id,order_key,recording_id)')
    conn.execute('CREATE INDEX ix_recommendation_candidate_recording ON recommendation_candidates(recording_id,pool_id)')
    for name, keys in [('band', 'intensity_band,genre_key'), ('genre', 'genre_key,intensity_band')]:
        conn.execute(f'CREATE INDEX ix_recommendation_radio_{name} ON recommendation_candidates'
                     f'(pool_id,{keys},order_key,recording_id) WHERE intensity_band IS NOT NULL')
    conn.execute('''CREATE VIEW resolved_recommendation_candidates AS
        SELECT * FROM (SELECT pool_id,recording_id,score,intensity_band,genre_key,
            row_number() OVER (PARTITION BY pool_id ORDER BY order_key,recording_id)-1 AS rank
            FROM recommendation_candidates) WHERE recording_id IS NOT NULL''')


def _display(conn):
    # Former pool hashes omitted reasons. Distinct generations could reuse
    # the same membership while showing different explanations.
    seen = {}
    for generation, surface, pool in conn.execute('''
            SELECT DISTINCT m.generation_id,m.surface,m.pool_id FROM recommendation_surface_pools m
            JOIN recommendation_generations g ON g.id=m.generation_id WHERE g.status='published'
            ORDER BY m.generation_id DESC''').fetchall():
        files = conn.execute('''SELECT chunk_key,filename,content_digest,byte_size FROM recommendation_chunks
            WHERE generation_id=? AND surface=? AND pool_id=? ORDER BY first_rank''',
            (generation, surface, pool)).fetchall()
        signature = tuple(row[2] for row in files)
        versions = seen.setdefault(pool, {})
        if signature in versions:
            target = versions[signature]
        else:
            target = pool
            if versions:
                target = conn.execute('''INSERT INTO recommendation_pools
                    (pool_key,input_fingerprint,content_digest,purpose,eligible_count,complete,live)
                    SELECT pool_key,input_fingerprint,content_digest,purpose,eligible_count,complete,1
                    FROM recommendation_pools WHERE id=?''', (pool,)).lastrowid
                conn.execute('''INSERT INTO recommendation_candidates
                    SELECT ?,recording_id,raw_key,order_key,score,intensity_band,genre_key,NULL,NULL,evaluated_at
                    FROM recommendation_candidates WHERE pool_id=?''', (target, pool))
            versions[signature] = target
            _explanations(conn, target, surface, files)
        if target != pool:
            conn.execute('UPDATE recommendation_surface_pools SET pool_id=? '
                         'WHERE generation_id=? AND surface=? AND pool_id=?', (target, generation, surface, pool))
    conn.execute('''UPDATE recommendation_generation_surfaces AS s SET output_count=(
        SELECT count(*) FROM recommendation_chunks c WHERE c.generation_id=s.generation_id
        AND c.surface=s.surface AND c.pool_id IS NULL) WHERE EXISTS (
        SELECT 1 FROM recommendation_chunks c WHERE c.generation_id=s.generation_id
        AND c.surface=s.surface AND c.pool_id IS NOT NULL)''')
    conn.execute('DELETE FROM collection_file_writes WHERE chunk_pool_id IS NOT NULL AND display_key IS NULL')
    conn.execute('''UPDATE collection_file_writes SET chunk_id=NULL,chunk_generation_id=NULL,chunk_filename=NULL,
        chunk_built_at=NULL,chunk_expires_at=NULL,chunk_pool_id=NULL,chunk_first_rank=NULL,chunk_last_rank=NULL
        WHERE chunk_pool_id IS NOT NULL''')


def _explanations(conn, pool, surface, files):
    missing = {}
    for key, path, digest, size in files:
        document = recommendation_content.read(path, digest, size, surface=surface, chunk_key=key)
        for rank, (kind, identity), fields in document['rows']:
            column = 'recording_id' if kind == 'recording' else 'raw_key'
            if 'unresolved_candidate' in fields:
                missing[identity] = fields['unresolved_candidate']
            changed = conn.execute(f'UPDATE recommendation_candidates SET reason=?,lane=? '
                                   f'WHERE pool_id=? AND {column}=? AND order_key=?',
                                   (fields.get('reason'), fields.get('lane'), pool, identity, rank))
            if changed.rowcount != 1:
                raise MigrationError('Recommendation explanation has no matching song')
    if missing:
        PREPARATION.write(conn, f'unresolved:{pool}', missing)


def install(conn, _context):
    _menus(conn)
    _rankings(conn)
    _display(conn)


def validate(conn):
    for sql in ('SELECT descriptor_id,genre FROM mix_choice_descriptor_genres',
                'SELECT opportunity_id,position,option_id,descriptor_id,genres_complete,origin FROM mix_choice_options',
                'SELECT pool_id,recording_id,order_key,score,reason,lane,evaluated_at FROM recommendation_candidates',
                'SELECT id FROM recommendation_pools'):
        conn.execute(sql + ' LIMIT 0')
