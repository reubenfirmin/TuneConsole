"""Complete accepted-input pages publish one group and measured-evidence update."""
import pytest

from tests.core.test_vibe_evidence_repository_updates_2249 import _evidence_plan
from yt_playlist.repos import prepared_inputs, worker_settings, vibe_model_queries


def test_prepared_page_replay_retraction_and_notification_rollback(store, monkeypatch):
    keys, ids = [], []
    for i in range(8):
        store.tracks.upsert_track(f'prepared-{i}', f'Prepared {i}', 'Prepared artist')
        rid = store.tracks.recording_for_source(f'prepared-{i}')
        ids.append(rid)
        keys.append(store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (rid,)).fetchone()[0])
        store.vibe_predictions.repository.publish_prepared(_evidence_plan(store, rid))
    fields = prepared_inputs.flatten({'library': {'genre': 'Ambient', 'year': '2000', 'audio': {}}, 'discovered': None})
    rows = [(key, fields, f'{i:064x}', False) for i, key in enumerate(keys)]
    group = int(worker_settings.read(store.conn, 'group_input_serial'))
    evidence = int(store.vibe_predictions.joint_revision())
    assert store.prepared_content.repository.publish_capture(rows, 10.) == 8
    assert int(worker_settings.read(store.conn, 'group_input_serial')) == group+1
    assert int(store.vibe_predictions.joint_revision()) == evidence+1
    assert store.prepared_content.repository.publish_capture(rows, 11.) == 0
    assert int(worker_settings.read(store.conn, 'group_input_serial')) == group+1
    assert int(store.vibe_predictions.joint_revision()) == evidence+1
    def abort(_conn):
        raise RuntimeError('evidence publication failed')
    with monkeypatch.context() as failure:
        failure.setattr(vibe_model_queries, 'evidence_changed', abort)
        with pytest.raises(RuntimeError, match='evidence publication'):
            store.prepared_content.repository.publish_capture([(keys[0], fields, 'f'*64, False)], 12.)
    assert store.conn.execute('SELECT digest FROM prepared_recording_inputs WHERE recording_id=?', (ids[0],)).fetchone()[0] == '0'*64
    assert int(worker_settings.read(store.conn, 'group_input_serial')) == group+1
    with store.conn.atomic():
        prepared_inputs.retire(store.conn, ids)
    assert int(worker_settings.read(store.conn, 'group_input_serial')) == group+2
    assert int(store.vibe_predictions.joint_revision()) == evidence+2


def test_unresolved_preparation_does_not_change_group_or_selected_evidence(store):
    group = worker_settings.read(store.conn, 'group_input_serial')
    evidence = store.vibe_predictions.joint_revision()
    fields = prepared_inputs.flatten({'library': None, 'discovered': None})
    store.prepared_content.repository.publish_capture([('unresolved-prepared', fields, 'e'*64, True)], 10.)
    assert worker_settings.read(store.conn, 'group_input_serial') == group
    assert store.vibe_predictions.joint_revision() == evidence
