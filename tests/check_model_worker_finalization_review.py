"""Complete a normal scheduled model fit and inspect the published serving rows."""
import logging
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from tests.model_refresh_support import seed
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import bounded_consumer_schema, native_sql_calls, without_query_timing
from yt_playlist.controllers.evidence_ledger import EvidenceLedger
from yt_playlist.rec import album_choices, choice_evidence, home_prepared
from yt_playlist.rec.rec_worker import RecWorker


pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('techno', 'Techno'), ('jazz', 'Jazz'), ('rock', 'Rock'))) as schema:
        yield schema


@pytest.mark.parametrize('saved_album', [False, True])
def test_scheduled_model_fit_finishes_and_serves_only_eligible_recordings(
        file_backed_store, monkeypatch, caplog, record_property, saved_album):
    store = file_backed_store
    seed(store)
    outside = {'key': 'outside|not saved', 'video_id': 'outside', 'title': 'Outside',
               'artist': 'Not saved', 'genre': 'Techno'}
    seed_publication_subjects(store, [outside], unowned=[outside['key']])
    if saved_album:
        store.collection.add_saved_album({'browse': 'saved-release', 'artist': 'Artist 0',
                                          'title': 'Saved release', 'genre': 'Techno',
                                          'year': '2000'})
    # Completing Home also polls TV. Supply a confirmed-empty catalog so this
    # model/Home check does not fail solely because its provider is disconnected.
    catalog = SimpleNamespace(search=lambda *args, **kwargs: [])
    ctx = SimpleNamespace(store=store, client_provider=lambda: {1: catalog}, now_fn=lambda: 2000.,
                          logger=logging.getLogger(__name__))
    worker = RecWorker(ctx)
    work = worker.work
    finished = Event()
    stages, publications, album_calculations, artifacts = [], [], [], []
    original_stage, original_advance = worker._stage, worker._advance
    original_publish = store.rec_model.repository.publish_model_state
    original_prepare, original_artifact = album_choices.prepare, EvidenceLedger.artifact

    def stage(name, *args, **kwargs):
        stages.append((name, store.conn.execute('PRAGMA query_only').fetchone()[0],
                       work.coordinator.current, get_ident()))
        return original_stage(name, *args, **kwargs)

    def publish(*args, **kwargs):
        publications.append((store.conn.execute('PRAGMA query_only').fetchone()[0],
                             work.coordinator.current, get_ident()))
        return original_publish(*args, **kwargs)

    def advance():
        result = original_advance()
        if result is None:
            finished.set()
        return result

    def prepare(reader, *args, **kwargs):
        album_calculations.append((reader._read_only, reader.conn is not store._connection))
        return original_prepare(reader, *args, **kwargs)

    def artifact(ledger, value):
        artifacts.append((ledger.repository.conn.execute('PRAGMA query_only').fetchone()[0],
                          work.coordinator.current, get_ident()))
        return original_artifact(ledger, value)

    monkeypatch.setattr(worker, '_stage', stage)
    monkeypatch.setattr(worker, '_advance', advance)
    monkeypatch.setattr(store.rec_model.repository, 'publish_model_state', publish)
    monkeypatch.setattr(album_choices, 'prepare', prepare)
    monkeypatch.setattr(EvidenceLedger, 'artifact', artifact)
    try:
        assert store.recommendations.head('home') is None
        assert worker._schedule(full=True)
        assert finished.wait(30), 'Scheduled model/serving continuation did not finish'
        assert work.wait(5)
        failures = [row.getMessage() for row in caplog.records if row.exc_info]
        head = store.recommendations.head('home')
        page = (store.recommendations.candidate_page('home', 'all', 'wheelhouse',
                                                    generation=head['id'], limit=256)
                if head is not None else None)
        keys = [row['key'] for row in page['tracks']] if page is not None else []
        record_property('entry_point', 'RecWorker._schedule(full=True) -> Activity.schedule -> PendingDispatch -> model and serving continuations')
        record_property('saved_album', saved_album)
        record_property('worker_failures', failures)
        record_property('read_compute_stages', stages)
        record_property('model_publications', publications)
        record_property('album_calculations', album_calculations)
        record_property('artifact_publications', artifacts)
        record_property('recording_model_published', bool(store.rec_model.recording_encoder()))
        record_property('artist_model_published', bool(store.rec_model.artist_encoder()))
        record_property('recording_vector_count', store.rec_model.rec_vectors_count())
        record_property('home_head', head)
        record_property('album_prepared', store.rec_proposals.get_proposals('album_prepared'))
        record_property('served_library_keys', keys)
        record_property('served_keys_are_eligible', set(keys) <= store.rec_query.library_keys())
        record_property('unsaved_key_excluded', outside['key'] not in keys)
        assert not failures, failures
        assert stages and all(row[1:3] == (1, True) for row in stages)
        assert publications and all(row[:2] == (0, True) for row in publications)
        assert len({row[-1] for row in publications}) == 1
        assert {row[-1] for row in stages}.isdisjoint(row[-1] for row in publications)
        assert album_calculations == [(True, True)]
        assert len(artifacts) >= 2 and all(row[:2] == (0, True) for row in artifacts)
        assert {row[-1] for row in artifacts} == {row[-1] for row in publications}
        assert store.rec_model.recording_encoder() and store.rec_model.rec_vectors_count() > 0
        assert store.rec_model.artist_encoder()
        albums = album_choices.load(store, 2000.)
        assert albums is not None
        assert bool(albums['items']) is saved_album
        if saved_album:
            assert [item['browse_id'] for item in albums['items']] == ['saved-release']
        assert choice_evidence.resolve_context(store, albums['context'])['at'] == 2000.
        assert store.rec_proposals.get_proposals(home_prepared.DISCOVERY_SURFACE) is not None
        assert store.rec_proposals.get_proposals(home_prepared.REVISIT_SURFACE) is not None
        assert head is not None
        assert page['exhausted'] and keys
        assert set(keys) <= store.rec_query.library_keys()
        assert outside['key'] not in keys
        record_property('home_generation', head['id'])
        record_property('excluded_unsaved_key', outside['key'])
    finally:
        worker.shutdown()
        worker.join(10)
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)
