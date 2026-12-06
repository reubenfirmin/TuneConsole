"""Challenge the observation callback with a real coordinator and retained choices."""
import logging
from types import SimpleNamespace

from yt_playlist.core.activity import Activity
from yt_playlist.core.worker_coordinator import Again
from yt_playlist.rec import choice_evidence
from yt_playlist.web.context import Ctx


def test_observation_callback_projects_choices_without_consulting_recommendations(file_backed_store):
    store = file_backed_store

    class UnexpectedRecommendations:
        def __getattr__(self, name):
            raise AssertionError(f'Observation projection consulted recommendations: {name}')

    work = Activity()
    work.coordinator.writer = store
    ctx = SimpleNamespace(store=store, work=work,
                          rec_worker=UnexpectedRecommendations(),
                          logger=logging.getLogger(__name__))
    now = 1791011400.
    offer = choice_evidence.issue(store, 'radio', [
        {'id': 'quiet', 'position': 1, 'label': 'Quiet'},
        {'id': 'loud', 'position': 2, 'label': 'Loud'},
    ], now, context={})
    choice_evidence.respond(store, offer, 'visible', now + 1, visible=['quiet', 'loud'])
    choice_evidence.respond(store, offer, 'choice', now + 2, option_id='quiet')
    assert len(list(store.choice_capture.file.rows())) == 3
    assert not store.rec_ledger.evidence().records('response')
    try:
        result = work.start_worker(lambda: Ctx._apply_observations(ctx)).result(5)
        assert result == Again(0)
        assert not list(store.choice_capture.file.rows())
        choices = [row for row in store.rec_ledger.evidence().records('response')
                   if row['kind'] == 'choice']
        assert len(choices) == 1
        assert choices[0]['option_id'] == 'quiet'
        assert not store.playback_feedback.pending()
    finally:
        work.close_admission()
        assert work.wait(5)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)
