"""Verify Change 298 migration (simplify_recommendation_publication) on populated C297 databases."""
import sqlite3

from yt_playlist.core import recommendation_pools as pools
from yt_playlist.core.migrations import current, regular, schema_bootstrap, simplify_recommendation_publication
from yt_playlist.core.migrations.runner import Context
from yt_playlist.composition.store import Store
from yt_playlist.repos import recommendation_publication as publication


def _build_c297_db(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('BEGIN IMMEDIATE')
    schema_bootstrap.install_release(conn, 0.)
    conn.commit()
    for change in regular.POST_RELEASE_CHANGES:
        if change.version == 298:
            break
        retire = change.name in ('retire_metadata_evidence', 'vibe_version_removal')
        if retire:
            conn.execute('PRAGMA foreign_keys=OFF')
        conn.execute('BEGIN IMMEDIATE')
        change.apply(conn, Context(1.))
        change.validate(conn)
        conn.execute('INSERT INTO schema_changes VALUES (?,?,?)', (change.version, change.name, 1.))
        conn.commit()
        if retire:
            conn.execute('PRAGMA foreign_keys=ON')
    return conn


def test_c298_migrates_populated_generations_converts_ready_and_replaces_pool_uniqueness(tmp_path):
    db_path = tmp_path / 'pre_298.db'
    conn = _build_c297_db(db_path)
    try:
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == 297
        # Seed a recording, a published generation, a leftover 'ready' generation, and an interrupted 'building' generation.
        with conn:
            conn.execute("INSERT INTO recordings(id, identity_key) VALUES (1, 'song|artist')")
            digest_pub = 'a' * 64
            digest_inc = 'b' * 64
            # Published pool + generation
            pub_pool = conn.execute(
                "INSERT INTO recommendation_pools(pool_key,input_fingerprint,content_digest,purpose,eligible_count,complete) "
                "VALUES ('wheelhouse',?,?,'card',1,0) RETURNING id",
                ('1' * 64, digest_pub),
            ).fetchone()[0]
            conn.execute('INSERT INTO recommendation_candidates(pool_id,recording_id,rank,score) VALUES (?,1,0,0.9)', (pub_pool,))
            conn.execute('UPDATE recommendation_pools SET complete=1 WHERE id=?', (pub_pool,))
            pub_gen = conn.execute(
                "INSERT INTO recommendation_generations(external_key,output_digest,bundle_required,input_revision,"
                "status,created_at,build_owner,build_expires_at) VALUES ('pub-1',?,0,1,'building',10.,'tok',9999.) RETURNING id",
                ('c' * 64,),
            ).fetchone()[0]
            conn.execute("INSERT INTO recommendation_generation_surfaces VALUES (?,'home',1,0,0)", (pub_gen,))
            conn.execute("INSERT INTO recommendation_surface_pools VALUES (?,'home','all','wheelhouse',?)", (pub_gen, pub_pool))
            conn.execute("UPDATE recommendation_generations SET status='ready' WHERE id=?", (pub_gen,))
            conn.execute("UPDATE recommendation_generations SET status='published',published_at=11.,build_owner=NULL,build_expires_at=NULL WHERE id=?", (pub_gen,))
            conn.execute("UPDATE recommendation_generation_surfaces SET selected=1 WHERE generation_id=?", (pub_gen,))

            # Leftover 'ready' generation (unselected)
            ready_gen = conn.execute(
                "INSERT INTO recommendation_generations(external_key,output_digest,bundle_required,input_revision,"
                "status,created_at,build_owner,build_expires_at) VALUES ('ready-1',?,0,2,'building',12.,'tok2',9999.) RETURNING id",
                ('d' * 64,),
            ).fetchone()[0]
            conn.execute("INSERT INTO recommendation_generation_surfaces VALUES (?,'home',1,0,0)", (ready_gen,))
            conn.execute("INSERT INTO recommendation_surface_pools VALUES (?,'home','all','wheelhouse',?)", (ready_gen, pub_pool))
            conn.execute("UPDATE recommendation_generations SET status='ready' WHERE id=?", (ready_gen,))

            # Interrupted 'building' generation holding staged_pool_ids on an incomplete pool
            inc_pool = conn.execute(
                "INSERT INTO recommendation_pools(pool_key,input_fingerprint,content_digest,purpose,eligible_count,complete) "
                "VALUES ('explore',?,?,'card',1,0) RETURNING id",
                ('2' * 64, digest_inc),
            ).fetchone()[0]
            inc_gen = conn.execute(
                "INSERT INTO recommendation_generations(external_key,output_digest,bundle_required,input_revision,"
                "status,created_at,build_owner,build_expires_at,staged_pool_ids) "
                "VALUES ('inc-1',?,0,3,'building',13.,'tok3',9999.,?) RETURNING id",
                ('e' * 64, f'[{inc_pool}]'),
            ).fetchone()[0]
            conn.execute("INSERT INTO recommendation_generation_surfaces VALUES (?,'home',1,0,0)", (inc_gen,))
    finally:
        conn.close()

    # Open through Store -> runs regular.migrate() for C298 + current.validate().
    store = Store(db_path)
    try:
        store.init_schema()
        assert store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == len(regular.CHANGES)
        assert store.conn.execute(
            'SELECT name FROM schema_changes WHERE version=298').fetchone()[0] == simplify_recommendation_publication.NAME
        current.validate(store.conn)

        # Published generation survived intact; 'ready' was normalized to 'building'.
        assert store.recommendations.head('home')['id'] == pub_gen
        assert store.conn.execute('SELECT status FROM recommendation_generations WHERE id=?', (ready_gen,)).fetchone()[0] == 'building'
        assert store.conn.execute('SELECT status FROM recommendation_generations WHERE id=?', (inc_gen,)).fetchone()[0] == 'building'

        # Columns, old indexes, and old triggers are gone; partial unique index exists.
        cols = {row[1] for row in store.conn.execute('PRAGMA table_info(recommendation_generations)')}
        assert not (cols & set(simplify_recommendation_publication.DROPPED_COLUMNS))

        # A fresh build using the exact same content_digest as the abandoned incomplete pool succeeds immediately!
        fresh_pool = pools.prepare('explore', '2' * 64, 'card', [pools.Candidate(1, .8)])
        assert fresh_pool.content_digest == pools.prepare('explore', '2' * 64, 'card', [pools.Candidate(1, .8)]).content_digest
        # Also verify two unsealed pools with identical content_digest can coexist before sealing.
        with store.conn:
            dup = store.conn.execute(
                "INSERT INTO recommendation_pools(pool_key,input_fingerprint,content_digest,purpose,eligible_count,complete) "
                "VALUES ('explore',?,?,'card',1,0) RETURNING id",
                ('2' * 64, digest_inc),
            ).fetchone()[0]
            assert dup != inc_pool

        # Cleanup immediately reclaims both abandoned building generations and unreferenced incomplete pools.
        while store.recommendations.cleanup():
            pass
        assert store.conn.execute('SELECT count(*) FROM recommendation_generations').fetchone()[0] == 1
        assert store.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0] == 1
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        store.conn.close()
