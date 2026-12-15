"""Repository-owned publication rules and the five trigger-only cutovers."""
from contextlib import closing
from dataclasses import replace
import json
from yt_playlist.core import sqlite as sqlite3
from types import SimpleNamespace

import pytest

from tests.publication_support import plan
from tests.store_fixture_support import file_consumer_store
from tests.test_audio_vibes import sample
from tests.core.test_repository_publication_guards_2249 import install_publication_predecessor
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular
from yt_playlist.core.migrations import (
    remove_recommendation_publication_guards, remove_embedding_publication_guards,
    remove_vibe_calculation_guards, remove_served_impression_triggers, remove_classifier_retirement_triggers,
)
from yt_playlist.repos import (
    acousticbrainz_projection, acousticbrainz_vibes, artist_catalog, catalog_keys, embedding_file_references, embeddings,
    metadata_native, provenance_file_writes,
    recommendation_pool_membership, vibe_model_queries,
)

CUTOVERS = (remove_recommendation_publication_guards, remove_embedding_publication_guards,
            remove_vibe_calculation_guards, remove_served_impression_triggers, remove_classifier_retirement_triggers)


def publish_predecessor(store, prepared):
    """Seed a selected, shared pair of lists using the installed schema."""
    from yt_playlist.repos import recommendation_outputs
    conn = store.conn
    with conn.atomic():
        generation = conn.execute("""INSERT INTO recommendation_generations
            (external_key,output_digest,bundle_required,input_revision,created_at)
            VALUES (?,?,0,1,10)""", (prepared.external_key, '1'*64)).lastrowid
        conn.executemany("""INSERT INTO recommendation_generation_surfaces
            (generation_id,surface,pool_count,output_count) VALUES (?,?,1,?)""",
            [(generation, 'home', 1), (generation, 'fresh', 0)])
        pool = prepared.slots[0].pool
    with store.conn.atomic():
        identity = store.conn.execute('INSERT INTO recommendation_pools '
            '(pool_key,input_fingerprint,content_digest,purpose,eligible_count) VALUES (?,?,?,?,?)',
            (pool.pool_key, pool.input_fingerprint, pool.content_digest, pool.purpose, len(pool.candidates))).lastrowid
        store.conn.executemany('INSERT INTO recommendation_candidates(pool_id,recording_id,rank,score) VALUES (?,?,?,?)',
                               ((identity, item.recording_id, i, item.score) for i, item in enumerate(pool.candidates)))
        store.conn.execute('UPDATE recommendation_pools SET complete=1 WHERE id=?', (identity,))
        store.conn.executemany('INSERT INTO recommendation_surface_pools VALUES (?,?,?,?,?)',
            ((generation, s.surface, s.mode_key, s.purpose, identity) for s in prepared.slots))

        files = recommendation_outputs.RecommendationFiles(recommendation_outputs.directory(conn))
        for output in prepared.outputs:
            key = output.chunk_key
            integrity = files.describe(output.encoded)
            seq = (conn.execute(
                "SELECT COALESCE(seq,0)+1 FROM sqlite_sequence WHERE name='collection_file_writes'"
            ).fetchone() or (1,))[0]
            receipt = conn.execute(
                "INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status) "
                "VALUES ('recommendation-output',?,?,?,'pending')",
                (json.dumps([seq, 'prepared_outputs', 'home', key], separators=(',', ':')), *integrity),
            ).lastrowid
            reference = files.publish_reserved(receipt, output.encoded, expected=integrity)
            conn.execute("""UPDATE collection_file_writes SET file_status='ready',chunk_id=?,chunk_generation_id=?,
                chunk_filename=?,chunk_built_at=10 WHERE file_address=?""",
                (receipt, generation, reference[0], receipt))
        conn.execute("UPDATE recommendation_generations SET status='published',published_at=11 WHERE id=?", (generation,))
        conn.execute("UPDATE recommendation_generation_surfaces SET selected=1 WHERE generation_id=?", (generation,))
    return SimpleNamespace(generation_id=generation)


def test_five_cutovers_preserve_rows_history_rollback_and_restart(tmp_path, monkeypatch, request):
    store = Store(tmp_path / 'publication.db')
    request.addfinalizer(store.conn.close)
    install_publication_predecessor(store, 324)
    publish_predecessor(store, plan(store, 'retained-upgrade'))
    conn = store.conn
    tables = ('recordings', 'track_sources', 'recommendation_generations', 'recommendation_pools',
              'recommendation_candidates', 'recommendation_generation_surfaces', 'recommendation_surface_pools',
              'collection_file_writes', 'measurements', 'predictions', 'settings')
    before = {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table}')] for table in tables}
    history = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
    changes = regular.CHANGES
    assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == 199
    first = changes[324]
    def interrupted(connection, context):
        first.apply(connection, context)
        raise RuntimeError('interrupted trigger removal')
    with monkeypatch.context() as trial:
        trial.setattr(regular, 'CHANGES', (*changes[:324], replace(first, apply=interrupted)))
        with pytest.raises(RuntimeError, match='interrupted trigger removal'):
            migrate(conn)
    assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == 199
    for version, count in zip(range(325, 330), (165, 157, 150, 148, 146), strict=True):
        with monkeypatch.context() as trial:
            trial.setattr(regular, 'CHANGES', changes[:version])
            migrate(conn)
        assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == count
        assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')][:324] == history
        for table in tables:
            assert [tuple(row) for row in conn.execute(f'SELECT * FROM {table}')] == before[table], table
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    with monkeypatch.context() as trial:
        trial.setattr(regular, 'CHANGES', changes[:329])
        with closing(Store.open_current(store._db_path).conn) as reopened:
            assert reopened.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == 329
    assert conn.execute("SELECT count(*) FROM recommendation_chunks").fetchone()[0] == 1


@pytest.mark.parametrize('replace_basis', (False, True))
@pytest.mark.parametrize('kind', ('recording', 'artist'))
def test_embedding_install_rechecks_owner_and_keeps_previous_basis(store, replace_basis, kind):
    for key in ('embedding-one', 'embedding-two'):
        store.tracks.upsert_track(key, key, key + ' artist')
    if kind == 'recording':
        name = 'rec_vectors'
        ids = [store.tracks.recording_for_source(key) for key in ('embedding-one', 'embedding-two')]
        keys = [store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (rid,)).fetchone()[0] for rid in ids]
    else:
        name = 'rec_artist_vectors'
        previous = store.conn.execute('SELECT id FROM artists ORDER BY id LIMIT 1').fetchone()[0]
        target = store.artists.ensure_artist('Canonical embedding artist', provider='youtube', provider_id='embedding-target')
        ids = [previous, target]
        keys = [f'@artist:{identity}' for identity in ids]
    with store.conn.atomic():
        embeddings.publish(store.conn, name, [(keys[1], b'\0' * 4)], model_version='original')
    publication = embeddings.prepare(store.conn, name, [(keys[0], b'\0' * 4)],
                                     replace=replace_basis, model_version='new' if replace_basis else 'original')
    with store.conn.atomic():
        if kind == 'recording':
            catalog_keys.redirect(store.conn, *ids, 'test', '{}')
        else:
            artist_catalog.redirect(store.conn, *ids, 'test', 10)
    before = embeddings.rows(store.conn, name)
    with pytest.raises(sqlite3.IntegrityError, match='retired'), store.conn.atomic():
        embedding_file_references.install_publication(store.conn, publication)
    assert embeddings.rows(store.conn, name) == before
    assert embeddings.head(store.conn, name) == ('original', 1)


def test_sample_links_validate_whole_batch_before_writing(store):
    samples = [{**sample(run_id=f'link-run-{i}'), 'video_id': f'link-{i}', 'title': f'Link {i}'} for i in range(2)]
    mids = []
    for item in samples:
        store.tracks.upsert_track(item['video_id'], item['title'], item['artist'])
        rid = store.tracks.recording_for_source(item['video_id'])
        store.audio_vibes.repository.reserve_sample(item, {'filename': 'sample-file', 'content_digest': 'a'*64},
                                                     10., expected=[])
        with store.conn.atomic():
            mids.append(store.conn.execute('INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest) '
                "VALUES (?,'relax',.5,1,'audio_measurement',?)", (rid, 'a'*64)).lastrowid)
    with pytest.raises(sqlite3.IntegrityError, match='another recording'), store.conn.atomic():
        vibe_model_queries.link_samples(store.conn, ((mids[0], samples[0]['id']), (mids[1], samples[0]['id'])))
    assert not store.conn.execute('SELECT 1 FROM measurement_samples').fetchone()
    with store.conn.atomic():
        vibe_model_queries.link_samples(store.conn, ((mids[0], samples[0]['id']), (mids[0], samples[0]['id'])))
        vibe_model_queries.retain_measurements(store.conn, mids)
    assert store.conn.execute('SELECT count(*) FROM measurement_samples').fetchone()[0] == 1
    assert provenance_file_writes.available(store.conn) and vibe_model_queries.available(store.conn)


def test_served_identity_resolution_preserves_raw_keys_and_replay_facts(store):
    for video, title in (('served-one', 'One'), ('served-two', 'Two')):
        store.tracks.upsert_track(video, title, 'Artist')
    ids = [store.tracks.recording_for_source(video) for video in ('served-one', 'served-two')]
    keys = [store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (rid,)).fetchone()[0] for rid in ids]
    with store.conn.atomic():
        store.conn.executemany('INSERT INTO recording_aliases VALUES (?,?,?)',
            [('unique', ids[0], 'test'), ('ambiguous', ids[0], 'test'), ('ambiguous', ids[1], 'test')])
    raw_keys = (keys[0], 'unique', 'ambiguous', 'unknown')
    for index, key in enumerate(raw_keys):
        store.rec_ledger.record_served_impressions(f'identity-{index}', 'explore',
            [{'identity_key': key, 'rank': 1, 'score': .5}], 10)
    with store.conn.atomic():
        catalog_keys.redirect(store.conn, ids[0], ids[1], 'test', '{}')
    store.rec_ledger.record_served_impressions('redirect', 'explore',
        [{'identity_key': keys[0], 'rank': 1, 'score': .5}], 10)
    rows = [tuple(row) for row in store.conn.execute('SELECT identity_key,raw_identity_key,recording_id '
                                                   'FROM rec_served_impressions ORDER BY id')]
    assert rows == [(keys[0], keys[0], ids[0]), (keys[0], 'unique', ids[0]),
                    ('ambiguous', 'ambiguous', None), ('unknown', 'unknown', None), (keys[1], keys[0], ids[1])]
    store.rec_ledger.record_served_impressions('redirect', 'explore',
        [{'identity_key': 'unknown', 'rank': 1, 'score': .1}], 20)
    assert tuple(store.conn.execute('SELECT identity_key,raw_identity_key,score,served_at '
                                    "FROM rec_served_impressions WHERE request_id='redirect'").fetchone()) == (
                                        keys[1], keys[0], .5, 10)


def test_classifier_changes_clear_old_estimates_before_installing_replacements(store):
    from tests.musical_support import record_acousticbrainz
    from yt_playlist.rec.acousticbrainz_vibes import FIELDS
    from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_CLASSIFIER_COLUMNS
    store.tracks.upsert_track('classifier', 'Classifier', 'Artist')
    entry = store.conn.execute("SELECT id FROM track_sources WHERE video_id='classifier'").fetchone()[0]
    record_acousticbrainz(store, entry, dict.fromkeys(FIELDS, .5))
    rid = store.tracks.recording_for_source('classifier')
    cols = ','.join('l.' + col for col in ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
    row = store.conn.execute(
        f'SELECT l.source_id,s.entity_id,{cols} '
        'FROM rec_musical_links l JOIN rec_musical_sources s ON s.id=l.source_id WHERE recording_id=?',
        (rid,),
    ).fetchone()
    source, mbid = row[0], row[1]
    classifiers = tuple(row[2:]) if row[2] is not None else None
    if classifiers is None:
        classifiers = (0.5,) * len(FIELDS)
        assigns = ','.join(f'{col}=?' for col in ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
        with store.conn.atomic():
            store.conn.execute(f'UPDATE rec_musical_links SET {assigns} WHERE recording_id=?',
                               (*classifiers, rid))
    def values():
        return acousticbrainz_projection.values(store.conn.execute(
            'SELECT * FROM recordings WHERE id=?', (rid,)).fetchone())
    with store.conn.atomic():
        acousticbrainz_projection.put(store.conn, rid, 'relax', .4)
    same = SimpleNamespace(deleted_inputs=(), classifier_inputs=((rid, source, mbid.lower(), classifiers),),
                           deleted_estimates=(), estimates=())
    with store.conn.atomic():
        acousticbrainz_vibes.publish(store.conn, same)
    assert values()
    changed = SimpleNamespace(deleted_inputs=(), classifier_inputs=((rid, source, mbid.lower(), (0.7,) * len(FIELDS)),),
                              deleted_estimates=(), estimates=((rid, 'energize', .7),))
    with pytest.raises(RuntimeError), store.conn.atomic():
        acousticbrainz_vibes.publish(store.conn, changed)
        raise RuntimeError('rollback')
    assert 'relax' in values()
    with store.conn.atomic():
        acousticbrainz_vibes.publish(store.conn, changed)
    assert values() == {'energize': .7}
    with store.conn.atomic():
        replacement_id = store.conn.execute(
            'INSERT INTO rec_musical_sources(provider,scope,entity_id) '
            "VALUES ('acousticbrainz','recording',?)",
            (mbid + '-new',),
        ).lastrowid
        metadata_native.replace_links(store.conn, rid, replacement_id, 'acousticbrainz', 'recording', 'replacement')
    assert values() == {}
