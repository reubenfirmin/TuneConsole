"""Independent acceptance of the ordinary rating command's worker admission."""
import logging
from types import SimpleNamespace

from tests.conftest import FakeClient
from yt_playlist.composition import playback_feedback
from tests.rec.test_taste_priority import DAY, add_backlog, home_pass, track
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE, PERMANENT_WORK
from yt_playlist.library.ops import PlaylistOps
from yt_playlist.rec import permanent_taste
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.rec.worker_queue import Job


def exercise_rating_admission(store, now, monkeypatch, *, add_history=True):
    try:
        account = store.accounts.get_master_account().id
    except ValueError:
        account = store.accounts.upsert_account('review-rating-listener', None, True)
    if add_history:
        add_backlog(store, account, now)
    artist = 'Review ordinary rating artist'
    key = track(store, 'review-ordinary-rating', artist)
    for days in (2, 1):
        store.history.record_play_event(account, key, 'review-ordinary-rating',
                                         now - days * DAY, source_timezone='UTC')
    previous = home_pass(store, now - 60)
    checkpoint = store.rec_proposals.get_proposals(PERMANENT_WORK)
    assert checkpoint and checkpoint['after'][0] < now - 30 * DAY
    assert f'artist:{artist}' not in previous['weights']

    provider = FakeClient()
    worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: now,
        client_provider=lambda: {account: provider}, logger=logging.getLogger(__name__)),
        enabled=False)
    # Keep dispatch synchronous. Model preparation may defer independently;
    # current evidence should not require a Home visit or a successful model fit.
    worker.enabled = True
    monkeypatch.setattr(worker, '_start_loop', lambda: None)
    stages = []
    deferred_model_jobs = []
    monkeypatch.setattr(worker, '_prepare_content', lambda: deferred_model_jobs.append('prepare'))
    monkeypatch.setattr(worker, '_do_rebuild', lambda: deferred_model_jobs.append('full'))

    def stage(name, target, *args, **kwargs):
        stages.append(name)
        if target is permanent_taste.prepare:
            return worker._stage(name, target, *args, page_size=8, **kwargs)
        return {'items': []} if name == 'Album choices' else False

    worker.tasks.stage = stage
    ops = PlaylistOps(store, lambda: {account: provider}, lambda: now)
    assert ops.set_rating('review-ordinary-rating', 'LIKE')['likeStatus'] == 'LIKE'
    assert provider.rated == [('review-ordinary-rating', 'LIKE')]
    assert not worker.jobs  # A rating never wakes recommendation grooming.
    worker.work.command(playback_feedback.drain, store)
    worker._schedule(full=False, ratings=True, taste=True)
    worker.work.command(lambda: list(worker._run_pending()))
    publication = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    observed = {'stages_after_rating': list(stages),
        'current_through': publication['current']['through'], 'requested_at': now,
        'pending_after_rating': list(worker.jobs.pending), 'deferred_model_jobs': deferred_model_jobs,
        'historical_cursor': store.rec_proposals.get_proposals(PERMANENT_WORK)['after'],
        'current_weight_after_rating': publication['weights'].get(f'artist:{artist}')}
    # Contrast with the actual Home admission method; this should not be needed
    # for the same already-confirmed Like to become useful.
    worker._schedule(full=False, home=True)
    worker.work.command(lambda: list(worker._run_pending()))
    after_home = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    assert after_home['current']['through'] == now
    assert after_home['weights'][f'artist:{artist}'] > 1
    observed.update(current_weight_after_home=after_home['weights'][f'artist:{artist}'],
                    stages_after_home=stages)
    worker.shutdown()
    worker.work.coordinator.shutdown()
    assert worker.work.coordinator.join(5)
    return observed


def test_confirmed_rating_admits_current_taste_without_home_visit(file_backed_store, monkeypatch):
    observed = exercise_rating_admission(file_backed_store, 200 * DAY + 3600, monkeypatch)
    assert observed['current_through'] == observed['requested_at'], observed
