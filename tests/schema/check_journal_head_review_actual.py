"""Read a captured library's queued head through its production readers."""
from contextlib import closing
import json
from threading import Event

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import playback_feedback
from yt_playlist.core.store import Store
from yt_playlist.library.choice_composition import responses
from yt_playlist.web.app import create_app


def test_inspect_saved_observation_head(record_property, monkeypatch):
    report = {'scope': 'Private actual-library snapshot; read saved observations, no audio'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    try:
        with closing((store := Store(path)).conn):
            store.init_schema()
            row = store.playback_feedback.next_observation()
            report['pending'] = store.playback_feedback.pending()
            report['head'] = row
            report['following'] = [
                {key: value[key] for key in ('sequence', 'kind', 'capture_id', 'observed_at')}
                for value in list(store.choice_capture.file.rows())[:12]]
            if row and row['kind'] == 'choice_response':
                identity = row['body']['data']['opportunity_id']
                report['pending_offer'] = store.choice_capture.get(identity)
                report['saved_offer'] = store.rec_ledger.evidence().get('opportunity', identity)
                report['normal_reader_offer'] = responses(store).opportunity(identity)
                report['matching_queued_offers'] = [
                    {'sequence': value['sequence'], 'capture_id': value['capture_id'],
                     'observed_at': value['observed_at']}
                    for value in store.choice_capture.file.rows(kind='choice_offer')
                    if value['body']['data']['record']['id'] == identity]
            # Observe the real app's scheduled projector, retaining the saved
            # queue unchanged. Only unrelated startup identification is disabled.
            seen = Event()
            drain = playback_feedback.drain
            def observe(subject, **kwargs):
                head = subject.playback_feedback.next_observation()
                try:
                    result = drain(subject, **kwargs)
                    report['scheduled_result'] = result
                    return result
                except Exception as error:
                    report['scheduled_exception'] = {'type': type(error).__name__, 'message': str(error)}
                    raise
                finally:
                    report['scheduled_head_before'] = head
                    report['scheduled_head_after'] = subject.playback_feedback.next_observation()
                    report['scheduled_query_only'] = subject.conn.execute('PRAGMA query_only').fetchone()[0]
                    seen.set()
            monkeypatch.setattr(playback_feedback, 'drain', observe)
            monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
            account = store.accounts.get_master_account().id
            app = create_app(store, lambda: {account: FakeClient()}, background_work=False)
            monkeypatch.setattr(app.state.local_music, 'schedule_identification', lambda: None)
            with TestClient(app, base_url='http://localhost') as http:
                report['normal_read_status'] = http.get('/track/recording/4965/rating').status_code
                assert seen.wait(30), 'No ordinary scheduled journal turn observed'
                report['pending_after_turn'] = store.playback_feedback.pending()
            record_property('observed', json.dumps(report))
    finally:
        report_file('journal-head-observed.json').write_text(json.dumps(report, indent=2))
