"""Enrichment waits in the coordinator, preserving the actual work to apply."""
from contextlib import nullcontext
import threading
from unittest.mock import Mock

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.controllers.enrichment_drain import EnrichmentBatch
from yt_playlist.providers.artwork import Artwork
from yt_playlist.core.worker_coordinator import WorkerCoordinator

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.mark.parametrize('kind', ['metadata', 'artwork'])
def test_enrichment_runs_after_grooming_without_another_admission_gate(kind):
    coordinator = WorkerCoordinator()
    entered, release = threading.Event(), threading.Event()
    queue, state, tracks, lookup = Mock(), Mock(), Mock(), Mock()
    if kind == 'metadata':
        lookup.return_value = {7, 9}
        command = EnrichmentBatch(queue, lambda: [], lookup, lambda track: None,
                                  now=lambda: 100, stopped=lambda: False)
        execute = lambda: command.run([{'job_id': 7}, {'job_id': 9}], 'queue',
                                       lambda: False, lambda **kwargs: None)
    else:
        state.due_artwork_retries.return_value = [{'entry_id': 7, 'release_ids': ['release']}]
        state.subject_guard.return_value = nullcontext()
        tracks.catalog_subject.return_value = {'id': 7, 'recording_id': 7, 'title': 'Song'}
        lookup.return_value.url, lookup.return_value.status = 'cover.jpg', 'found'
        execute = Artwork(state, tracks, lookup, Mock(), now=lambda: 100).retry_due

    def groom():
        entered.set()
        assert release.wait(5)

    grooming = coordinator.submit(groom)
    assert entered.wait(5)
    try:
        enrichment = coordinator.submit(execute)
        assert not enrichment.done()
        lookup.assert_not_called()
        release.set()
        grooming.result(5)
        result = enrichment.result(5)
        lookup.assert_called_once()
        if kind == 'metadata':
            assert result == {7, 9}
            queue.mark_recordings_enriched.assert_called_once_with({7, 9}, 100)
        else:
            assert result == 1
            state.record_artwork_result.assert_called_once()
    finally:
        release.set()
        coordinator.shutdown()
        assert coordinator.join(5)
