"""Ordinary evidence and restart admission must not depend on Home or a fit."""
from contextlib import closing
import logging
from types import SimpleNamespace

from tests.rec.test_taste_priority import DAY, add_backlog, home_pass, track
from yt_playlist.core import playback_feedback
from yt_playlist.core.listening_calendar import day_at
from yt_playlist.core.rec_model_policy import CHOICE_SUPPORT_SURFACE, PERMANENT_SURFACE, PERMANENT_WORK
from yt_playlist.core.store import Store
from yt_playlist.library import rating_projection
from yt_playlist.rec import layers, permanent_taste
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.rec.worker_queue import Job


def admitted_worker(store, now, monkeypatch, *, page_size=8):
    worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: now,
        client_provider=dict, logger=logging.getLogger(__name__)), enabled=False)
    worker.enabled = True
    monkeypatch.setattr(worker, '_start_loop', lambda: None)
    stages = []

    def stage(name, target, *args, **kwargs):
        assert target is permanent_taste.prepare, name
        stages.append(name)
        return worker._stage(name, target, *args, page_size=page_size, **kwargs)

    worker.tasks.stage = stage
    return worker, stages


def exercise_poll_admission(store, now, monkeypatch, *, add_history=True, page_size=8):
    try:
        account = store.accounts.get_master_account().id
    except ValueError:
        account = store.accounts.upsert_account('current-input-listener', None, True)
    if add_history:
        add_backlog(store, account, now)
    artist = 'Current poll artist'
    key = track(store, 'current-poll-play', artist)
    track(store, 'current-poll-liked', artist)
    choice_key = track(store, 'current-poll-choice', 'Current choice artist')
    feedback_key = track(store, 'current-poll-feedback', 'Current feedback artist')
    control = track(store, 'current-poll-control', 'Unqualified poll artist')
    choices = {}

    def feedback(database, at):
        session = layers.PlaybackSession(str(account), at, at)
        database.player_events.record_steering('artist:Current steering artist', 'taste_genres', 1, at, session)
        database.player_events.record_sound_feedback([feedback_key], 'song_sound', 1, at, account, at)
        choices[day_at(at, 'UTC')] = (session.episode, 1.)
        database.rec_proposals.put_proposals(CHOICE_SUPPORT_SURFACE,
            {'version': str(at), 'tracks': {choice_key: choices}}, at)

    for at in (now - 2 * DAY, now - DAY):
        store.history.record_play_event(account, key, 'current-poll-play', at, source_timezone='UTC')
        store.history.record_play_event(account, control, 'current-poll-control', at, source_timezone='UTC')
        feedback(store, at)
    rating_projection.record_confirmed(store, account, 'current-poll-liked', 'LIKE', now - 2 * DAY + 60)
    before = home_pass(store, now - 60, page_size=page_size)
    axes = (f'artist:{artist}', 'artist:Current steering artist', 'artist:Current feedback artist',
            'artist:Current choice artist')
    assert all(axis not in before['weights'] for axis in axes)
    cursor = store.rec_proposals.get_proposals(PERMANENT_WORK)
    assert cursor['after'][0] < now - 30 * DAY

    # Use an exact-video observation from the ordinary durable playback inbox.
    # Metadata refresh invalidation belongs to #1996; this recording already
    # has its metadata. No Home job or model trigger is injected.
    playback_feedback.capture(store, 'live', account, {
        'videoId': 'current-poll-play', 'title': 'current-poll-play', 'artist': artist,
        'metadataVerified': False, 'videoVerified': True, 'timeZone': 'UTC'}, now)
    store.history.record_play_event(account, control, 'current-poll-control', now, source_timezone='UTC')
    feedback(store, now)
    worker, stages = admitted_worker(store, now, monkeypatch, page_size=page_size)
    worker.work.command(playback_feedback.drain, store)
    worker._schedule(full=False, taste=True)
    assert worker.jobs.has(Job.TASTE) and not worker.jobs.has(Job.HOME)
    worker.work.command(lambda: list(worker._run_pending()))
    after = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    progress = store.rec_proposals.get_proposals(PERMANENT_WORK)
    assert all(after['weights'][axis] > 1. for axis in axes)
    assert all(after['facets'][axis]['days'] == 3 for axis in axes)
    assert 'artist:Unqualified poll artist' not in after['weights']
    assert progress['until'] == cursor['until']
    assert tuple(progress['after']) > tuple(cursor['after'])
    assert stages == ['permanent listener evidence']
    assert not worker.jobs
    evidence = after['evidence'][axes[0]]
    assert after['facets'][axes[0]]['support'] == 1.5
    assert any(event['source'] == 'Play' and event['at'] == now for event in evidence)

    # Persist another activity while the worker is down. A new worker has no
    # in-memory dirty flags; its ordinary first poll must discover this and
    # resume the same historical cursor, without counting old support twice.
    path = store._db_path
    worker.work.coordinator.shutdown()
    assert worker.work.coordinator.join(5)
    store.conn.close()
    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        later = now + DAY
        restarted.history.record_play_event(account, key, 'current-poll-play', later, source_timezone='UTC')
        feedback(restarted, later)
        fresh, restart_stages = admitted_worker(restarted, later, monkeypatch, page_size=page_size)
        fresh._schedule(full=False, taste=True)
        fresh.work.command(lambda: list(fresh._run_pending()))
        latest = restarted.rec_proposals.get_proposals(PERMANENT_SURFACE)
        resumed = restarted.rec_proposals.get_proposals(PERMANENT_WORK)
        assert latest['current']['through'] == later
        assert all(latest['facets'][axis]['days'] == 4 for axis in axes)
        assert resumed['until'] == cursor['until']
        assert tuple(resumed['after']) > tuple(progress['after'])
        assert restart_stages == ['permanent listener evidence']
        assert not fresh.jobs
        assert all(event in latest['evidence'][axes[0]] for event in evidence)
        fresh.work.coordinator.shutdown()
        assert fresh.work.coordinator.join(5)
        assert restarted.rec_model.baseline_weights(later)[axes[0]] == latest['weights'][axes[0]]
        return {'current_through': after['current']['through'], 'restart_through': latest['current']['through'],
                'current_facets': {axis: after['facets'][axis] for axis in axes},
                'restart_facets': {axis: latest['facets'][axis] for axis in axes},
                'cursor_before': cursor['after'], 'cursor_after': progress['after'],
                'cursor_after_restart': resumed['after'], 'historical_cutoff': cursor['until'],
                'stages': stages, 'restart_stages': restart_stages}


def test_play_feedback_and_choices_publish_without_home_and_resume_after_restart(file_backed_store, monkeypatch):
    exercise_poll_admission(file_backed_store, 200 * DAY + 3600, monkeypatch)


def test_taste_failure_retries_without_another_event_or_home_visit(file_backed_store, monkeypatch):
    worker, _ = admitted_worker(file_backed_store, 200 * DAY, monkeypatch)
    calls = []

    def prepare():
        calls.append(True)
        if len(calls) == 1:
            raise ValueError('interrupted preparation')
        return False

    monkeypatch.setattr(worker.tasks, 'taste', prepare)
    clock = [100.]
    monkeypatch.setattr('yt_playlist.rec.rec_worker.time.monotonic', lambda: clock[0])
    worker._schedule(full=False, taste=True)
    worker.work.command(lambda: list(worker._run_pending()))
    assert worker.jobs.retry[Job.TASTE].failures == 1
    # No event-driven poll or retry loop exists between grooming turns.
    assert not worker.jobs
    clock[0] += worker.groom_interval_s
    worker._schedule(full=False, taste=True)
    worker.work.command(lambda: list(worker._run_pending()))
    assert calls == [True, True]
    assert worker.jobs.retry[Job.TASTE].failures == 0
    assert worker.jobs.retry[Job.TASTE].retry_at == clock[0] + 30


def test_current_taste_precedes_failed_collection_cleanup(file_backed_store, monkeypatch):
    from yt_playlist.controllers.recommendation_jobs import PendingCommands
    worker, _ = admitted_worker(file_backed_store, 200 * DAY, monkeypatch)
    calls = []
    monkeypatch.setattr(worker.tasks, 'taste', lambda: calls.append('taste'))

    def unavailable(self, batch):
        calls.append('collection cleanup')
        raise ValueError('unrelated collection work failed')

    monkeypatch.setattr(PendingCommands, 'cleanup', unavailable)
    worker._schedule(full=True, taste=True)
    worker.work.command(lambda: list(worker._run_pending()))
    assert calls == ['taste', 'collection cleanup']
    assert not worker.jobs.has(Job.TASTE)
