"""Complete score, link, profile and album writes invalidate measured evidence."""
from contextlib import closing
from dataclasses import replace

import pytest

from tests.genre_catalog_support import bound_catalog
from tests.core.predecessor_catalog import seed_entry
from yt_playlist.composition.store import Store
from yt_playlist.core.artist_credits import Credit, Member
from yt_playlist.core.migrations import migrate, regular, schema_bootstrap
from yt_playlist.core.migrations import remove_vibe_evidence_triggers, remove_vibe_link_triggers, remove_album_evidence_triggers
from yt_playlist.core.vibe_publication import PreparedVibes
from yt_playlist.providers.base import MetadataObservation
from yt_playlist.rec import musical_profiles, vibe_heuristic
from yt_playlist.repos import album_catalog, album_tracklists, metadata_native, vibe_model_queries
from yt_playlist.repos.collection import CollectionRepo


def _evidence_revision(store):
    return int(store.vibe_predictions.joint_revision())


def _evidence_entry(store, suffix='one'):
    entry = store.tracks.upsert_track(f'evidence-{suffix}', f'Evidence {suffix}', 'Evidence artist')
    return entry, store.tracks.recording_for_source(f'evidence-{suffix}')


def _evidence_plan(store, rid, count=1):
    first = store.conn.execute('SELECT coalesce(max(id),0)+1 FROM measurements').fetchone()[0]
    plan = PreparedVibes([], [], [], [], [], set())
    plan.measurements = [(first+i, rid, 'relax', .7, 1., 'audio_measurement', f'evidence-{first+i}', 20.)
                         for i in range(count)]
    plan.publications = [(rid, 'relax', .7, 1., 'audio_measurement', first+i, None, None, None, None)
                         for i in range(count)]
    return plan


def _evidence_rows(store):
    return {table: list(map(tuple, store.conn.execute(f'SELECT * FROM {table} ORDER BY 1,2')))
            for table in ('measurements', 'recording_vibes', 'rec_vibe_pending', 'rec_musical_sources',
                          'rec_musical_links', 'albums', 'album_tracklists', 'album_track_occurrences',
                          'album_occurrence_sources', 'album_item_observations')}


@pytest.mark.parametrize('version,upgrade,before_count,after_count', [
    (314, remove_vibe_evidence_triggers, 283, 277),
    (315, remove_vibe_link_triggers, 277, 274),
    (316, remove_album_evidence_triggers, 274, 264),
])
def test_evidence_cutovers_preserve_data_history_and_rollback(tmp_path, monkeypatch, version, upgrade, before_count, after_count):
    bound_catalog(monkeypatch)
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:version])
    store = Store(tmp_path / f'evidence-{version}.db')
    with closing(store.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:-1])
            migrate(conn)
            store.init_schema()
        entry = seed_entry(conn, 'evidence-one', 'Evidence one', 'Evidence artist')
        rid = conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry,)).fetchone()[0]
        # Seed the historical format without invoking destination-schema writers.
        with conn.atomic():
            measurement = conn.execute(
                'INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest,measured_at) '
                "VALUES (?,'relax',.7,1,'audio_measurement','evidence-1',20)", (rid,)).lastrowid
            conn.execute('INSERT INTO recording_vibes(recording_id,vibe,score,support,source,measurement_id,artist_key) '
                         "VALUES (?,'relax',.7,1,'audio_measurement',?,'[1]')", (rid, measurement))
        store.collection.cache_album_tracklist('evidence-album', 'Evidence album', 'Evidence artist', None,
                                              [], entries=[{'entry_id': entry}])
        before = _evidence_rows(store)
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        triggers = dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'"))
        change = regular.CHANGES[-1]
        def interrupted(connection, context):
            change.apply(connection, context)
            raise RuntimeError('interrupted evidence migration')
        with monkeypatch.context() as failure:
            failure.setattr(regular, 'CHANGES', (*regular.CHANGES[:-1], replace(change, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted evidence'):
                migrate(conn)
        assert dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'")) == triggers
        migrate(conn)
        remaining = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        assert set(triggers) - remaining == set(upgrade.NAMES)
        assert (len(triggers), len(remaining)) == (before_count, after_count)
        assert _evidence_rows(store) == before
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:-1] == history
        store.init_schema()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_selected_publication_invalidates_warm_index_once_and_replay_is_quiet(store):
    entry, rid = _evidence_entry(store)
    cold = vibe_heuristic.evidence_indexes(store, ['relax'], {1, 2})['relax']
    plan = _evidence_plan(store, rid, 128)
    prior = _evidence_revision(store)
    store.vibe_predictions.repository.publish_prepared(plan)
    assert _evidence_revision(store) == prior+1
    warm = vibe_heuristic.evidence_indexes(store, ['relax'], {1, 2})['relax']
    assert warm is not cold
    assert warm.by_artist[1][rid]['measurement'] == plan.measurements[-1][0]
    replay = PreparedVibes([], [], [], plan.publications[-1:], [], set())
    store.vibe_predictions.repository.publish_prepared(replay)
    assert _evidence_revision(store) == prior+1
    assert vibe_heuristic.evidence_indexes(store, ['relax'], {1, 2})['relax'] is warm
    artist = store.artists.ensure_artist('Replacement artist')
    store.artists.repository.store_credit(entry, Credit('Replacement artist',
        (Member(artist, 'Replacement artist'),)), 'fixture', 30.)
    assert _evidence_revision(store) == prior+2
    assert artist in vibe_heuristic.evidence_indexes(store, ['relax'], {1, artist})['relax'].by_artist
    store.vibe_predictions.repository.publish_prepared(PreparedVibes([], [], [], [], [(rid, 'relax')], set()))
    assert _evidence_revision(store) == prior+3
    assert not vibe_heuristic.evidence_indexes(store, ['relax'], {1, 2})['relax'].by_artist
    store.vibe_predictions.repository.publish_prepared(PreparedVibes([], [], [], [], [(rid, 'relax')], set()))
    assert _evidence_revision(store) == prior+3


def test_artist_batch_includes_collaborations_once_and_preserves_scores(store):
    selected = []
    artists = [store.artists.ensure_artist(name) for name in ('Evidence artist', 'Guest', 'Unrelated')]
    for suffix, credits in [('solo', artists[:1]), ('duet', artists[1::-1]), ('unrelated', artists[2:])]:
        entry, rid = _evidence_entry(store, suffix)
        store.artists.repository.store_credit(entry, Credit(suffix,
            tuple(Member(artist, str(artist)) for artist in credits)), 'fixture', 20.)
        plan = _evidence_plan(store, rid)
        store.vibe_predictions.repository.publish_prepared(plan)
        selected.append(rid)

    def evidence(artists):
        return vibe_heuristic.evidence_indexes(store, ['relax'], artists)['relax']

    full = evidence({1, 2, 3})
    solo = evidence({1})
    assert set(solo.by_artist) == {1}
    assert list(solo.by_artist[1]) == selected[:2]
    assert solo.predict([1], None) == full.predict([1], None)
    duet = evidence({1, 2}).predict([1, 2], None)
    assert duet == full.predict([1, 2], None)
    assert duet['recordings'] == 2
    assert evidence({2}).predict([2], None) == full.predict([2], None)


def test_original_history_without_a_selected_score_does_not_invalidate_evidence(store):
    _, rid = _evidence_entry(store)
    plan = _evidence_plan(store, rid)
    plan.publications = []
    before = _evidence_revision(store)
    store.vibe_predictions.repository.publish_prepared(plan)
    assert _evidence_revision(store) == before


def test_native_link_replacement_replay_and_source_profile_pages(store):
    entry, _ = _evidence_entry(store)
    def deliver(entity, run, at):
        store.enrichment_state.record_metadata_observations(entry, 'evidence-provider', [MetadataObservation(
            'tags', [{'name': 'Ambient'}], 'artist', entity, 'reported')], run_id=run, now=at)
    prior = _evidence_revision(store)
    deliver('a', 'first', 10)
    assert _evidence_revision(store) == prior+1
    deliver('a', 'first', 10)
    assert _evidence_revision(store) == prior+1
    deliver('b', 'second', 11)
    assert _evidence_revision(store) == prior+2
    assert store.conn.execute('SELECT count(*) FROM rec_musical_links').fetchone()[0] == 1
    key = store.conn.execute('SELECT source_id FROM rec_musical_links').fetchone()[0]
    # A full page requeues the source; publishing the same profile again is quiet.
    for page, increment in ((1, 1), (2, 0)):
        source, pending, ids = store.musical_profiles.source_input(key, limit=1)
        profile = musical_profiles.source_profile(source)
        before = _evidence_revision(store)
        store.musical_profiles.publish_source(key, pending, ids, musical_profiles.canonical(profile),
            musical_profiles.VERSION, musical_profiles.digest(profile), 20+page, limit=1)
        assert _evidence_revision(store) == before+increment


def test_native_admission_shared_link_writer_coalesces_multiple_entities(store):
    entry, rid = _evidence_entry(store)
    observations = [MetadataObservation('tags', [{'name': 'Ambient'}], scope, scope, 'reported')
                    for scope in ('artist', 'release', 'recording')]
    before = _evidence_revision(store)
    with store.conn.atomic():
        metadata_native.record(store.conn, entry, 'evidence-direct', observations,
                               run_id='first', now=10, recording_id=rid)
    assert _evidence_revision(store) == before+1
    with store.conn.atomic():
        metadata_native.record(store.conn, entry, 'evidence-direct', observations,
                               run_id='first', now=10, recording_id=rid)
    assert _evidence_revision(store) == before+1


def test_classifier_and_selected_score_changes_publish_one_notification(store):
    _, rid = _evidence_entry(store)
    with store.conn.atomic():
        source_id = store.conn.execute(
            'INSERT INTO rec_musical_sources(provider,scope,entity_id,revision) '
            "VALUES ('acousticbrainz','recording','mbid',1)"
        ).lastrowid
        store.conn.execute(
            "INSERT INTO rec_musical_links(source_id,recording_id,delivery_id) VALUES (?,?,?)",
            (source_id, rid, 'run'),
        )
    plan = _evidence_plan(store, rid)
    plan.classifier_inputs = [(rid, source_id, 'mbid', (0.5,) * 8)]
    before = _evidence_revision(store)
    store.vibe_predictions.repository.publish_prepared(plan)
    assert _evidence_revision(store) == before+1
    same = PreparedVibes([], [], [], plan.publications, [], set(), classifier_inputs=plan.classifier_inputs)
    store.vibe_predictions.repository.publish_prepared(same)
    assert _evidence_revision(store) == before+1
    same.deleted_inputs = [(rid,)]
    same.classifier_inputs = []
    store.vibe_predictions.repository.publish_prepared(same)
    assert _evidence_revision(store) == before+2
    store.vibe_predictions.repository.publish_prepared(same)
    assert _evidence_revision(store) == before+2


def test_album_publication_association_retirement_and_cache_refresh(store):
    entry, rid = _evidence_entry(store)
    store.vibe_predictions.repository.publish_prepared(_evidence_plan(store, rid))
    before_index = vibe_heuristic.evidence_indexes(store, ['relax'], {1})['relax']
    before = _evidence_revision(store)
    store.collection.cache_album_tracklist('evidence-album', 'Evidence album', 'Evidence artist', None,
                                          [], entries=[{'entry_id': entry}] * 128)
    assert _evidence_revision(store) == before+1
    aid = store.collection.album_id('evidence-album')
    index = vibe_heuristic.evidence_indexes(store, ['relax'], {1})['relax']
    assert index is not before_index and index.by_artist[1][rid]['album'] == str(aid)
    with store.conn.atomic():
        album_tracklists.associate(store.conn, aid, entry, 'youtube')
    assert _evidence_revision(store) == before+2
    with store.conn.atomic():
        album_tracklists.associate(store.conn, aid, entry, 'youtube')
    assert _evidence_revision(store) == before+2
    # A partial revision never replaces the completed album head.
    head = store.conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?', (aid,)).fetchone()[0]
    store.collection.cache_partial_album('evidence-album', 'Evidence album', 'Evidence artist', None,
                                         [{'entry_id': entry}] * 128, expected_count=200)
    assert _evidence_revision(store) == before+3
    partial = store.conn.execute("SELECT id FROM album_tracklists WHERE status='partial'").fetchone()[0]
    assert store.conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?', (aid,)).fetchone()[0] == head
    with store.conn.atomic():
        CollectionRepo(store).delete_tracklists([partial])
    assert _evidence_revision(store) == before+4
    with store.conn.atomic():
        CollectionRepo(store).delete_tracklists([partial])
        assert album_tracklists.collect(store.conn, provider='youtube', provider_id='evidence-album', keep=0) is False
    assert _evidence_revision(store) == before+4


def test_unbound_album_reassociation_moves_evidence_once(store):
    _, old = _evidence_entry(store)
    _, new = _evidence_entry(store, 'two')
    with store.conn.atomic():
        aid = album_catalog.observe(store.conn, 'evidence-unbound', title='Unbound', artist='Evidence artist')
        tracklist = album_tracklists.begin(store.conn, aid, 'evidence-unbound', expected_count=1)
        album_tracklists.occurrence(store.conn, tracklist, recording_id=old, position=0)
        album_tracklists.finish(store.conn, tracklist, complete=True)
    prior = _evidence_revision(store)
    with store.conn.atomic():
        album_tracklists.reassociate(store.conn, old, new)
    assert _evidence_revision(store) == prior+1
    assert store.conn.execute('SELECT recording_id FROM album_track_occurrences').fetchone()[0] == new
    with store.conn.atomic():
        album_tracklists.reassociate(store.conn, old, new)
        album_tracklists.reassociate(store.conn, new, new)
    assert _evidence_revision(store) == prior+1


@pytest.mark.parametrize('operation', ['score', 'link', 'album', 'reassociate'])
def test_evidence_notification_failure_rolls_back_complete_write(store, monkeypatch, operation):
    entry, rid = _evidence_entry(store)
    _, other = _evidence_entry(store, 'two')
    with store.conn.atomic():
        aid = album_catalog.observe(store.conn, 'evidence-rollback', title='Rollback', artist='Evidence artist')
        store.conn.execute('INSERT INTO album_item_observations(album_id,recording_id,provider) VALUES (?,?,?)',
                           (aid, rid, 'fixture'))
    before = _evidence_rows(store)
    def abort(conn):
        conn.execute('UPDATE rec_vibe_pending SET evidence_revision=evidence_revision+1 WHERE position=0')
        raise RuntimeError('failed evidence notification')
    monkeypatch.setattr(vibe_model_queries, 'evidence_changed', abort)
    with pytest.raises(RuntimeError, match='failed evidence'):
        if operation == 'score':
            store.vibe_predictions.repository.publish_prepared(_evidence_plan(store, rid))
        elif operation == 'link':
            store.enrichment_state.record_metadata_observations(entry, 'evidence-rollback', [MetadataObservation(
                'tags', [{'name': 'Ambient'}], 'artist', 'a', 'reported')], run_id='run', now=10)
        else:
            with store.conn.atomic():
                if operation == 'album':
                    album_tracklists.cache(store.conn, aid, 'evidence-rollback', [], entries=[{'entry_id': entry}])
                else:
                    album_tracklists.reassociate(store.conn, rid, other)
    assert _evidence_rows(store) == before


def test_evidence_notifications_require_the_owning_transaction(store):
    with pytest.raises(RuntimeError, match='outer transaction'):
        vibe_model_queries.evidence_changed(store.conn)
