"""An unrelated metadata update must not hide an already selected due retry."""
import json

import pytest

from tests.store_fixture_support import file_consumer_store
from tests.test_catalog_song_versions import official
from yt_playlist.repos import catalog_grooming, worker_settings


@pytest.mark.parametrize('later_metadata', [False, True])
def test_completed_sweep_checkpoint_keeps_the_selected_due_recording(
        file_consumer_store, monkeypatch, later_metadata, record_property):
    store = file_consumer_store
    early = official(store, 'retry-source', 'Deferred song')
    other = official(store, 'unrelated-source', 'Other song')
    state = {'metadata_search': True, 'cursor': other['recording_id'],
             'retries': {str(early['recording_id']): 50}}
    with store.conn.atomic():
        worker_settings.save(store.conn, catalog_grooming.WORK_STATE, json.dumps(state))
    prepare = catalog_grooming.prepare_work_subject
    completed = []

    def receive_metadata_after_selection(conn, now):
        subject, checkpoint = prepare(conn, now)
        assert subject['recording_id'] == early['recording_id']
        assert checkpoint['next_at'] > now and 'cursor' not in checkpoint
        completed.append({'selected': subject['recording_id'], 'checkpoint': checkpoint})
        if later_metadata:
            store.tracks.set_track_genre(other['id'], 'House')
        return subject, checkpoint

    monkeypatch.setattr(catalog_grooming, 'prepare_work_subject', receive_metadata_after_selection)
    selected = store.tracks.next_catalog_work_subject(100)
    saved = json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE))
    observed = {'later_metadata': later_metadata, 'completed': completed,
                'served_subject': selected and selected['recording_id'], 'saved': saved}
    record_property('catalog_retry_publication', json.dumps(observed))
    assert selected is not None, observed
    assert selected['recording_id'] == early['recording_id']
    assert saved == completed[0]['checkpoint']
    assert saved['retries'] == state['retries']
