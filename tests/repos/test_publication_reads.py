"""Committed foreground reads remain available during an atomic bundle write."""
from concurrent.futures import ThreadPoolExecutor
import json
from yt_playlist.core import sqlite as sqlite3
import threading

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.repos.model_state import ArtistModelUpdate, RecordingModelUpdate
from yt_playlist.core import json_cache
from yt_playlist.core.db_revisions import Revisions
from yt_playlist.rec import content_model, embedding_vectors, radio_candidate_inputs
from yt_playlist.core.json_cache import encode_proposals
from tests.recommendation_support import publish_bundles


@pytest.mark.parametrize('file_backed', [True, False])
def test_settings_lookup_reuses_available_connection_and_owned_transaction(
        tmp_path, monkeypatch, file_backed, consumer_store):
    store = consumer_store(tmp_path / 'lookup.db' if file_backed else ':memory:')
    store.settings.set_setting('config_input', 'old')

    def no_reader(**options):
        pytest.fail('An owned transaction opened another connection')

    try:
        assert store.settings.get_setting('config_input') == 'old'
        assert store.settings.get_setting('missing', 'default') == 'default'
        store._close_reader_pool(permanent=False)
        monkeypatch.setattr(store, '_make_reader', no_reader)
        with store._lock:
            store.conn.execute("UPDATE settings SET value='uncommitted' WHERE key='config_input'")
            try:
                assert store.settings.get_setting('config_input') == 'uncommitted'
                assert store.settings.get_settings_with_prefix('config_') == {
                    'config_input': 'uncommitted'}
                # Publication guards and callers inside transactions use the same connection.
                assert not store.rec_proposals.has_proposals('mode_bundles')
                assert store.rec_proposals.get_proposals('mode_bundles') is None
            finally:
                store.conn.rollback()
        monkeypatch.undo()
        assert store.settings.get_setting('config_input') == 'old'
    finally:
        store.conn.close()


def test_model_updates_and_related_settings_share_a_commit(tmp_path, consumer_store):
    store = consumer_store(tmp_path / 'models.db')
    try:
        model = store.rec_model
        model.publish_model_state(recording=RecordingModelUpdate(generation='old-generation'),
                                  artist=ArtistModelUpdate(fit_fingerprint='old-fit'),
                                  related_settings={'config_input': 'old-version'})
        with pytest.raises(sqlite3.IntegrityError, match='Collection state requires its domain owner'):
            model.publish_model_state(recording=RecordingModelUpdate(generation='new-generation'),
                                      artist=ArtistModelUpdate(fit_fingerprint='new-fit'),
                                      related_settings={'config_input': 'new-version',
                                                        'rec_content_generation': 'wrong owner'})
        assert model.recording_state().generation == 'old-generation'
        assert model.artist_state().fit_fingerprint == 'old-fit'
        assert store.settings.get_setting('config_input') == 'old-version'
    finally:
        store.conn.close()


def test_radio_inputs_are_coherent_and_reader_closes_after_explanations(tmp_path, monkeypatch, consumer_store):
    from yt_playlist.core import recommendation_content
    from yt_playlist.repos.recommendation_publications import RecommendationPublicationsRepo
    store = consumer_store(tmp_path / 'radio.db')
    store.tracks.upsert_track('video', 'Song', 'Artist', None, 200)
    old_model = json.dumps({'cat': {'old': 0}})
    new_model = json.dumps({'cat': {'new': 0}})
    store.rec_model.publish_model_state(recording=RecordingModelUpdate(generation='old', encoder=old_model))
    publish_bundles(store, {'_meta': {'musical_generation': 'old'},
        'all': {'wheelhouse': [{'key': 'song|artist', 'video_id': 'video',
                               'title': 'Song', 'artist': 'Artist', 'reason': 'Retained explanation'}]}}, 1)
    from yt_playlist.rec.stored_radio import PreparedRadio
    prepared_radio = PreparedRadio(store, 1)
    original_reader, connections = store._make_reader, []

    def reader(**options):
        view = original_reader(**options)
        connections.append(view.conn)
        return view

    space_id = embedding_vectors.content_space_id
    from yt_playlist.core.recommendation_pools import RankingChange
    slot = ('home', 'all', 'wheelhouse')
    recording = store.recommendations.page(*slot)[0]['recording_id']
    try:
        def publish_during_read(view, **kwargs):
            assert view.conn is not store.conn
            result = space_id(view, **kwargs)
            # A real commit while the input reader is pinned must not mix generations.
            with store._lock:
                store.rec_model.publish_model_state(recording=RecordingModelUpdate(generation='new', encoder=new_model))
                store.recommendations.revise_rankings(*slot,
                    [RankingChange(recording, 0, .75, 'Changed')], evaluated_at=2)
            return result

        def no_global_decode(*args, **kwargs):
            pytest.fail('Typed Radio inputs inflated a retired global JSON bundle')

        original_read, observations = RecommendationPublicationsRepo.explanations, []

        def read(repo, pairs):
            assert not store._lock.held_by_current_thread
            assert repo.conn in connections
            explanations = original_read(repo, pairs)
            observations.extend(explanations.values())
            return explanations

        store._close_reader_pool(permanent=False)
        monkeypatch.setattr(store, '_make_reader', reader)
        monkeypatch.setattr(embedding_vectors, 'content_space_id', publish_during_read)
        monkeypatch.setattr(json_cache, 'decode', no_global_decode)
        monkeypatch.setattr(recommendation_content, 'decode', no_global_decode)
        monkeypatch.setattr(RecommendationPublicationsRepo, 'explanations', read)
        generation, encoding_model, space, modes, bundles = radio_candidate_inputs.prepared_inputs(
            store, prepared=prepared_radio)

        assert generation == 'old' and encoding_model == old_model
        assert space == content_model.content_model_fingerprint(json.loads(old_model))
        assert modes == {}
        assert bundles['all']['wheelhouse'][0]['key'] == 'song|artist'
        assert bundles['all']['wheelhouse'][0]['reason'] == 'Retained explanation'
        assert ('Retained explanation', None) in observations
        assert not store._lock.held_by_current_thread
        assert len(connections) == 1
        assert not connections[0].in_transaction
        store._close_reader_pool(permanent=False)
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            connections[0].execute('SELECT 1')
        assert store.rec_model.recording_state().generation == 'new'
        with store.read_view() as current:
            assert current.recommendations.candidate_page(*slot)['tracks'][0]['reason'] == 'Changed'
    finally:
        prepared_radio.close()
        store.conn.close()
