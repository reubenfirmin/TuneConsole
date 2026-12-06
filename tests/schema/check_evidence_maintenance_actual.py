"""Opt-in maintenance admission and preservation on the managed actual library."""
from contextlib import closing
import json
from threading import Event
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.rec.test_evidence_storage_finalization import workers
from yt_playlist.core.activity import WorkBudgetExceeded, work_budget
from yt_playlist.core.store import Store
from yt_playlist.rec import choice_evidence
from yt_playlist.repos.evidence_files import EvidenceFileRepo


def test_actual_maintenance_publishes_progress_and_allows_frontend_rating(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    with closing((store := Store(path)).conn):
        store.init_schema()
        recording = store.conn.execute('SELECT id FROM recordings ORDER BY id LIMIT 1').fetchone()[0]
        playlist = store.conn.execute('SELECT playlist_id FROM playlist_tracks LIMIT 1').fetchone()[0]
        membership = store.playlists.get_playlist_track_ids(playlist)
        ledger = store.rec_ledger.evidence()
        now = time.time()
        offer, response = 'maintenance-actual-kept', 'maintenance-actual-choice'
        ledger.put('opportunity', offer, {'schema': 1, 'id': offer, 'format': 'radio',
            'at': now, 'observed_at': now, 'episode_id': offer,
            'context': ledger.artifact({'at': now}), 'options': [{'id': 'quiet'}]})
        ledger.put('response', response, {'schema': 1, 'id': response, 'opportunity_id': offer,
            'kind': 'choice', 'option_id': 'quiet', 'at': now, 'observed_at': now})
        expected = ledger.get('opportunity', offer), ledger.get('response', response)
        entered, release = Event(), Event()
        references = EvidenceFileRepo.references
        reads, publications = [], []

        def observed_references(repository, keys=None):
            result = references(repository, keys)
            if store.conn.execute('PRAGMA query_only').fetchone()[0] == 1:
                reads.append(len(result))
                if not entered.is_set():
                    entered.set()
                    assert release.wait(20)
            return result

        monkeypatch.setattr(EvidenceFileRepo, 'references', observed_references)
        with workers(store) as work:
            finalize = work.coordinator.finalize

            def observe(callback, *args, **kwargs):
                def publish():
                    role = store.conn.execute('PRAGMA query_only').fetchone()[0]
                    publications.append((callback.__qualname__, role))
                    return callback(*args, **kwargs)
                return finalize(publish)

            monkeypatch.setattr(work.coordinator, 'finalize', observe)

            def maintain():
                try:
                    with work_budget(30):
                        return choice_evidence.maintain_storage(store, now)
                except WorkBudgetExceeded:
                    return {'deferred': True}

            maintenance = work.start_worker(maintain, worker='evidence_storage')
            try:
                assert entered.wait(20)
                desired = 'DISLIKE'

                def rate():
                    with store.tracks.repository.rating_transaction():
                        store.tracks.repository.rate_recording(recording, desired, now)

                work.submit(rate).result(10)
                assert store.tracks.recording_rating_status(recording) == desired
                assert not maintenance.done()
            finally:
                release.set()
                result = maintenance.result(60)
        assert reads and all(role == 0 for _, role in publications)
        assert any(name == 'EvidenceFileRepo.update_maintenance' for name, _ in publications)
        assert not getattr(store, '_evidence_recovery_failed', False)
        assert store.playlists.get_playlist_track_ids(playlist) == membership
        assert (ledger.get('opportunity', offer), ledger.get('response', response)) == expected
        state = store.evidence_files.maintenance_state()
        assert bool(state['pending']) == bool(result.get('deferred'))
        report.update(result=result, maintenance_state=state, read_sizes=reads,
            publications=publications, playlist_id=playlist, playlist_sources=len(membership),
            protected_offer=offer, protected_response=response,
            frontend_rating={'recording_id': recording, 'status': desired}, status='passed')
        report_file('evidence-maintenance-actual.json').write_text(json.dumps(report, indent=2) + '\n')
