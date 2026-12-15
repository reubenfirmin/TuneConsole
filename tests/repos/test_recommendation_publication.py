"""Ordered model publication preserves progress and acknowledges completed fits."""
from dataclasses import replace
from yt_playlist.core import sqlite as sqlite3
import struct
from unittest.mock import Mock

import pytest

from yt_playlist.composition import model_composition
from yt_playlist.rec import embed, embedding_vectors as vectors, model_calculations
from yt_playlist.repos.model_state import RecordingModelUpdate
from yt_playlist.core.rec_model_policy import VectorChanges
from yt_playlist.repos.state_document_files import MODEL_STATE, Owner


def assert_prepared_changes(changes, expected):
    assert {name: replace(delta, publication=None) for name, delta in changes.items()} == expected
    assert all(delta.publication is not None and delta.publication.name == name
               for name, delta in changes.items())


@pytest.fixture(autouse=True)
def canonical_vector_owners(store):
    # Publication fixtures own real subjects independently of the vector writer.
    with store.conn:
        store.conn.executemany('INSERT INTO recordings(identity_key) VALUES (?)',
            [(key,) for key in ('song', 'same', 'update', 'removed', 'added', 'a', 'b', 'c')])
        store.conn.execute("INSERT INTO artists(id,name,provisional) VALUES (1,'Artist',1)")
        store.conn.execute("INSERT INTO artist_aliases VALUES (1,'artist','fixture')")


def test_publication_owners_commit_their_own_writes(store):
    store.rec_refresh.enqueue()
    revision = store.rec_refresh.revision()
    store.rec_refresh.acknowledge(revision)
    assert store.rec_refresh.revision() is None
    assert not store.conn.in_transaction


def test_completed_fit_leaves_only_requests_received_during_calculation(store):
    store.rec_refresh.enqueue()
    captured = store.rec_refresh.revision()
    store.rec_refresh.enqueue()
    latest = store.rec_refresh.revision()
    store.rec_refresh.complete_fit(captured)
    assert store.rec_refresh.pending_count() == 1
    assert store.rec_refresh.revision() == latest
    store.rec_refresh.complete_fit(latest)
    store.rec_refresh.acknowledge(captured)
    assert store.rec_refresh.pending_count() == 0
    assert store.rec_refresh.revision() is None


def test_settings_publication_owns_its_write_without_an_outer_transaction(store):
    store.settings.publish_values({'generation': 'new'})
    assert store.settings.get_setting('generation') == 'new'
    assert not store.conn.in_transaction


def test_model_state_failure_keeps_published_vectors_and_pending_queue_for_retry(store, monkeypatch):
    old, new = struct.pack('f', 1), struct.pack('f', 2)
    store.rec_model.replace_rec_vectors([('song', old)])
    store.rec_model.publish_model_state(recording=RecordingModelUpdate(generation='old'))
    store.rec_refresh.enqueue()
    revision = store.rec_refresh.revision()
    prepared = {'vectors': {'rec_vectors': [('song', new)]}, 'settings': {},
                'recording': RecordingModelUpdate(generation='new'), 'artist': None, 'tracks': 1}
    calculate = Mock(return_value=prepared)
    monkeypatch.setattr(model_calculations, 'calculate', calculate)
    original = Owner.write
    def fail(owner, conn, name, value):
        if owner == MODEL_STATE and name == 'recording_model_state':
            raise OSError('late publication failure')
        return original(owner, conn, name, value)
    with monkeypatch.context() as failed:
        failed.setattr(Owner, 'write', fail)
        with pytest.raises(OSError, match='late publication failure'):
            model_composition.preparation(store).rebuild(10)
    assert not store.conn.in_transaction
    assert store.rec_model.get_rec_vectors() == [('song', new)]
    assert store.rec_model.recording_state().generation == 'old'
    assert store.rec_refresh.revision() == revision
    assert model_composition.preparation(store).rebuild(10) is prepared
    assert store.rec_model.get_rec_vectors() == [('song', new)]
    assert store.rec_model.recording_state().generation == 'new'
    assert store.rec_refresh.revision() is None
    assert [call.args[1] for call in calculate.call_args_list] == [10, 10]


@pytest.mark.parametrize('space', ['settings', 'arbitrary_sql'])
def test_vector_publisher_rejects_other_owners_and_sql(store, space):
    store.settings.set_setting('preserved', 'yes')
    with store.read_snapshot() as snapshot, pytest.raises(ValueError, match='model table'):
        changes = {'rec_vectors': VectorChanges((('song', struct.pack('f', 1)),), ()),
                   space: VectorChanges((), ())}
        snapshot.publish_ordered(lambda: store.rec_model.publish_training_generation(changes))
    assert store.rec_model.get_rec_vectors() == []
    assert store.settings.get_setting('preserved') == 'yes'


def test_vector_changes_preserve_unchanged_rows_and_omit_unrequested_spaces(store):
    old, new = struct.pack('f', 1), struct.pack('f', 2)
    store.rec_model.replace_rec_vectors([('same', old), ('update', old), ('removed', old)])
    store.rec_model.replace_rec_artist_vectors([('artist', old)])
    with store.read_snapshot() as snapshot:
        changes = snapshot.store.rec_model.prepare_training_changes({
            'rec_vectors': [('same', old), ('update', new), ('added', new)]})
        assert_prepared_changes(changes, {
            'rec_vectors': VectorChanges((('update', new), ('added', new)), ('removed',))})
        assert snapshot.publish_ordered(lambda: store.rec_model.publish_training_generation(changes))
    assert dict(store.rec_model.get_rec_vectors()) == {'same': old, 'update': new, 'added': new}
    assert store.rec_model.get_rec_artist_vectors() == [('@artist:1', old)]


def test_identical_vectors_do_not_write_or_invalidate_an_existing_snapshot(store):
    blob = struct.pack('f', 1)
    store.rec_model.replace_rec_vectors([('song', blob)])
    with store.read_snapshot() as previous, store.read_snapshot() as snapshot:
        assert previous.store.rec_model.get_rec_vectors() == [('song', blob)]
        changes = snapshot.store.rec_model.prepare_training_changes({'rec_vectors': [('song', blob)]})
        assert changes == {}
        before = store.conn.total_changes
        assert snapshot.publish_ordered(lambda: store.rec_model.publish_training_generation(changes))
        assert store.conn.total_changes == before
        assert previous.publish(lambda: None)


def test_empty_target_removes_a_space_and_invalidates_its_readers(store):
    store.rec_model.replace_rec_vectors([('song', struct.pack('f', 1))])
    with store.read_snapshot() as previous, store.read_snapshot() as snapshot:
        previous.store.rec_model.get_rec_vectors()
        changes = snapshot.store.rec_model.prepare_training_changes({'rec_vectors': []})
        assert_prepared_changes(changes, {'rec_vectors': VectorChanges((), ('song',))})
        assert snapshot.publish_ordered(lambda: store.rec_model.publish_training_generation(changes))
        assert not previous.publish(lambda: pytest.fail('missed changed vector space'), validate_inputs=True)
    assert store.rec_model.get_rec_vectors() == []


def test_concurrent_model_write_invalidates_prepared_delta(store):
    old, new, latest = (struct.pack('f', n) for n in (1, 2, 3))
    store.rec_model.replace_rec_vectors([('song', old)])
    with store.read_snapshot() as snapshot:
        changes = snapshot.store.rec_model.prepare_training_changes({'rec_vectors': [('song', new)]})
        store.rec_model.replace_rec_vectors([('song', latest)])
        assert not snapshot.publish_ordered(lambda: store.rec_model.publish_training_generation(changes), validate_inputs=True)
    assert store.rec_model.get_rec_vectors() == [('song', latest)]


def test_delta_preparation_requires_snapshot_and_rejects_duplicate_keys(store):
    with pytest.raises(RuntimeError, match='snapshot'):
        store.rec_model.prepare_training_changes({})
    with store.read_snapshot() as snapshot, pytest.raises(ValueError, match='Duplicate'):
        snapshot.store.rec_model.prepare_training_changes({'rec_vectors': [('song', b'a'), ('song', b'b')]})


@pytest.mark.parametrize('space', [
    '', '_content', '_discovered_content', '_artist', '_artist_content',
])
def test_delta_loads_and_tied_rankings_match_full_replacement(store, space):
    replace = getattr(store.rec_model, f'replace_rec{space}_vectors')
    load = getattr(store.rec_model, f'get_rec{space}_vectors')
    blob = struct.pack('ff', 1, 0)
    keys = ['a', 'b', 'c']
    if 'artist' in space:
        with store.conn:
            store.conn.executemany('INSERT INTO artists(id,name,provisional) VALUES (?,?,1)',
                                   [(2, 'B'), (3, 'C')])
        keys = ['@artist:1', '@artist:2', '@artist:3']
    replace([(keys[0], blob), (keys[2], blob)])
    target = [(key, blob) for key in keys]
    with store.read_snapshot() as snapshot:
        changes = snapshot.store.rec_model.prepare_training_changes({f'rec{space}_vectors': target})
        assert snapshot.publish_ordered(lambda: store.rec_model.publish_training_generation(changes))
    rows = load()
    keys, matrix, _ = vectors.load_vector_rows(rows)
    ranked = embed._rank(keys, matrix, matrix[0], set(), 3)
    replace(target)
    expected_keys, expected_matrix, _ = vectors.load_vector_rows(load())
    assert rows == target
    assert ranked == embed._rank(expected_keys, expected_matrix, expected_matrix[0], set(), 3)


def test_discovery_order_only_change_preserves_the_encoder_order(store):
    blob = struct.pack('f', 1)
    store.rec_model.replace_rec_discovered_content_vectors([('b', blob), ('a', blob)])
    target = [('a', blob), ('b', blob)]
    with store.read_snapshot() as snapshot:
        changes = snapshot.store.rec_model.prepare_training_changes({'rec_discovered_content_vectors': target})
        assert_prepared_changes(changes, {
            'rec_discovered_content_vectors': VectorChanges(tuple(target), (), replace=True)})
        assert snapshot.publish_ordered(lambda: store.rec_model.publish_training_generation(changes))
    assert store.rec_model.get_rec_discovered_content_vectors() == target


def test_discovery_updates_and_appends_do_not_require_replacement(store):
    old, new = struct.pack('f', 1), struct.pack('f', 2)
    store.rec_model.replace_rec_discovered_content_vectors([('b', old), ('a', old)])
    target = [('b', new), ('a', old), ('c', new)]
    with store.read_snapshot() as snapshot:
        changes = snapshot.store.rec_model.prepare_training_changes({'rec_discovered_content_vectors': target})
        assert_prepared_changes(changes, {
            'rec_discovered_content_vectors': VectorChanges((('b', new), ('c', new)), ())})
        assert snapshot.publish_ordered(lambda: store.rec_model.publish_training_generation(changes))
    assert store.rec_model.get_rec_discovered_content_vectors() == target
