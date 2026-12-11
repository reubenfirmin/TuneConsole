"""The three moved file references survive collection and restart."""
from contextlib import closing

from tests.store_fixture_support import file_consumer_store
from yt_playlist.repos import recommendation_outputs
from yt_playlist.repos import model_state
from yt_playlist.composition.store import Store
from yt_playlist.repos.collection_retention import OwnershipScan


def test_moved_outputs_are_independent_and_readable_after_restart(file_consumer_store, tmp_path):
    store = file_consumer_store
    conn = store.conn
    assert {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}.isdisjoint({
        'library_taste_summary', 'listener_model_documents', 'taste_model_state', 'model_autotune_output',
    })

    store.rec_model.publish_model_state(
        recording=model_state.RecordingModelUpdate(encoder='{"recording":1}', generation='first'),
        artist=model_state.ArtistModelUpdate(encoder='{"artist":1}', fit_fingerprint='artist fit'))
    surface = recommendation_outputs.RADIO_SEED_SURFACE
    raw_offer = '{"tracks":[]}'
    store.settings.set_values({surface: raw_offer})
    old_recording = store.rec_model.recording_state().reference
    artist = store.rec_model.artist_state()
    saved_offer = recommendation_outputs.saved_reference(conn, recommendation_outputs.RADIO_SEED_OWNER)

    store.rec_model.publish_model_state(recording=model_state.RecordingModelUpdate(encoder='{"recording":2}'))
    recording = store.rec_model.recording_state()
    assert recording.reference != old_recording
    assert recording.generation == 'first'
    assert store.rec_model.artist_state() == artist
    assert recommendation_outputs.saved_reference(conn, recommendation_outputs.RADIO_SEED_OWNER) == saved_offer

    model_paths = {recording.reference[0], artist.reference[0]}
    assert OwnershipScan().required(conn, model_paths | {old_recording[0]}, 128) == model_paths
    with closing(store.group_evidence.output_collector()) as collector:
        paths = [saved_offer['filename'], str(tmp_path / 'orphan.json')]
        assert store.group_evidence.repository.protected_output_files(paths, collector.owners) == {paths[0]}

    restored = Store(store._db_path)
    with closing(restored.conn):
        restored.init_schema()
        assert restored.rec_model.recording_encoder() == '{"recording":2}'
        assert restored.rec_model.artist_encoder() == '{"artist":1}'
        assert restored.settings.get_setting(surface) == raw_offer
        for expected, relocated in ((recording, restored.rec_model.recording_state()),
                                    (artist, restored.rec_model.artist_state())):
            assert expected.reference == relocated.reference
        relocated = recommendation_outputs.saved_reference(restored.conn, recommendation_outputs.RADIO_SEED_OWNER)
        assert relocated == saved_offer
