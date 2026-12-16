"""Existing document owners notify only when their retained reference changes."""
import pytest

from yt_playlist.repos import collection_recovery_epoch as epoch, model_state, spotify_records, sync_state
from yt_playlist.repos import discovery_candidates, discovery_provenance, artist_catalog


def test_model_reference_relocation_replay_clear_and_rollback(store, monkeypatch):
    update = model_state.RecordingModelUpdate()
    before = epoch.revision(store.conn)
    with store.conn.atomic():
        model_state.save_recording(store.conn, update, ('reference', 'a'*64, 10))
    assert epoch.revision(store.conn) == before+1
    with store.conn.atomic():
        model_state.save_recording(store.conn, update, model_state.UNCHANGED)
        model_state.relocate(store.conn, 'recording', 'reference')
    assert epoch.revision(store.conn) == before+1
    def abort(conn):
        raise RuntimeError('reference notification failed')
    with monkeypatch.context() as failure:
        failure.setattr(epoch, 'changed', abort)
        with pytest.raises(RuntimeError, match='reference notification'):
            with store.conn.atomic():
                model_state.relocate(store.conn, 'recording', 'replacement')
    assert model_state.recording(store.conn).reference[0] == 'reference'
    with store.conn.atomic():
        model_state.save_recording(store.conn, update, None)
    assert epoch.revision(store.conn) == before+2


def test_spotify_bulk_retirement_marks_once_and_sync_progress_without_reference_is_quiet(store):
    before = epoch.revision(store.conn)
    with store.conn.atomic():
        sync_state.begin(store.conn, 1.)
    assert epoch.revision(store.conn) == before
    with store.conn.atomic():
        for identity in range(3):
            spotify_records.save(store.conn, spotify_records.IMPORT+str(identity),
                                 {'id': identity, 'recovery_filename': f'reference-{identity}'})
    assert epoch.revision(store.conn) == before+3
    with store.conn.atomic():
        spotify_records.clear(store.conn, spotify_records.IMPORT)
    assert epoch.revision(store.conn) == before+4
    with store.conn.atomic():
        spotify_records.clear(store.conn, spotify_records.IMPORT)
    assert epoch.revision(store.conn) == before+4


def test_artist_reference_publication_and_retirement(store):
    with store.conn.atomic():
        artist = artist_catalog.ensure(store.conn, 'Recovery artist')
        discovery_candidates.admit_artist(store.conn, artist, 1., None, 1.)
    before = epoch.revision(store.conn)
    with store.conn.atomic():
        discovery_provenance.write_explanation_reference(store.conn, artist, ('reference', 'a'*64, 10))
    assert epoch.revision(store.conn) == before+1
    with store.conn.atomic():
        discovery_provenance.write_explanation_reference(store.conn, artist, ('reference', 'a'*64, 10))
    assert epoch.revision(store.conn) == before+1
    with store.conn.atomic():
        discovery_candidates.clear_artist(store.conn, artist)
    assert epoch.revision(store.conn) == before+2
