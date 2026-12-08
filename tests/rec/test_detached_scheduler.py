"""Scheduler policy over fake commands and a controlled clock, without SQLite."""
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.core.activity import WorkClosing
from yt_playlist.rec.progressive import SourceTurns
from yt_playlist.rec.worker_dispatch import PendingDispatch
from yt_playlist.rec.worker_queue import Job, PendingJobs

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.fixture
def scheduler():
    jobs, clock = PendingJobs(), [100.]
    commands = Mock(spec_set=['evidence', 'retention', 'observations_pending', 'taste',
        'ratings', 'prepare', 'full_due', 'rebuild', 'bundles', 'projection', 'home',
        'poll_tv', 'choices', 'artwork', 'stories', 'tv', 'groups'])
    for name in ('observations_pending', 'taste', 'prepare', 'home', 'choices', 'stories'):
        getattr(commands, name).return_value = False
    commands.ratings.return_value = set()
    commands.full_due.return_value = True
    commands.tv.return_value = False, False
    stop = Mock(spec_set=['is_set'])
    stop.is_set.return_value = False
    def schedule(**flags):
        for name, value in flags.items():
            if value:
                jobs.merge(Job(name))
    dispatch = PendingDispatch(jobs, commands, stop=stop, lock=RLock(),
        checkpoint=Mock(), schedule=Mock(side_effect=schedule), active=Mock(), running=Mock(),
        clock=lambda: clock[0], logger=Mock())
    return SimpleNamespace(jobs=jobs, commands=commands, clock=clock, dispatch=dispatch)


def test_coalesces_full_and_preserves_an_arrival_during_execution(scheduler):
    s = scheduler
    s.jobs.merge(Job.FULL)
    s.jobs.merge(Job.FULL)
    s.commands.rebuild.side_effect = lambda: s.jobs.merge(Job.RATINGS)
    list(s.dispatch.steps())
    s.commands.rebuild.assert_called_once_with()
    s.commands.ratings.assert_called_once_with()
    names = [entry[0] for entry in s.commands.mock_calls]
    assert names.index('rebuild') < names.index('ratings')
    assert not s.jobs
    s.dispatch.running.assert_called_with(False)


def test_retention_failure_backs_off_independently_while_features_and_arrivals_progress(scheduler):
    s = scheduler
    s.jobs.merge(Job.ARTWORK, {1})
    s.jobs.merge(Job.RETENTION)
    s.jobs.merge(Job.HOME)
    def fail():
        s.jobs.merge(Job.ARTWORK, {2})
        raise RuntimeError('retention interrupted')
    s.commands.retention.side_effect = fail
    list(s.dispatch.steps())
    assert not s.jobs
    assert s.jobs.retry[Job.RETENTION].retry_at == 105
    s.commands.home.assert_called_once_with()
    assert s.commands.artwork.call_args_list == [call([1]), call([2])]


def test_failed_full_fit_keeps_bundle_repair_without_replaying_full(scheduler):
    s = scheduler
    s.jobs.merge(Job.FULL)
    s.jobs.merge(Job.BUNDLES)
    s.commands.rebuild.side_effect = RuntimeError('fit failed')
    list(s.dispatch.steps())
    s.commands.rebuild.assert_called_once_with()
    s.commands.bundles.assert_called_once_with()
    assert s.jobs.retry[Job.FULL].dirty and s.jobs.retry[Job.FULL].retry_at == 102


def test_full_backoff_keeps_ratings_responsive(scheduler):
    s = scheduler
    s.jobs.retry[Job.FULL].retry_at = 160
    s.jobs.merge(Job.FULL)
    s.jobs.merge(Job.RATINGS)
    list(s.dispatch.steps())
    s.commands.rebuild.assert_not_called()
    s.commands.ratings.assert_called_once_with()
    assert s.jobs.retry[Job.FULL].dirty and s.jobs.retry[Job.FULL].retry_at == 160


@pytest.mark.parametrize('queued', [False, True])
def test_preparation_joins_one_bundle_turn(scheduler, queued):
    s = scheduler
    s.jobs.merge(Job.PREPARE)
    if queued:
        s.jobs.merge(Job.BUNDLES)
    s.commands.prepare.return_value = True
    list(s.dispatch.steps())
    s.commands.bundles.assert_called_once_with()
    assert s.dispatch.schedule.call_count == (0 if queued else 1)


@pytest.mark.parametrize('failure,deadline', [(False, 105), (True, 160)])
def test_tv_fast_fill_does_not_override_provider_failure_backoff(scheduler, failure, deadline):
    s = scheduler
    s.jobs.merge(Job.TV)
    if failure:
        s.commands.tv.side_effect = RuntimeError('provider unavailable')
    else:
        s.commands.tv.return_value = True, True
    list(s.dispatch.steps())
    assert s.jobs.retry[Job.TV].retry_at == deadline and s.jobs.retry[Job.TV].dirty


def test_cancellation_propagates_before_later_commands(scheduler):
    s = scheduler
    s.jobs.merge(Job.PREPARE)
    s.jobs.merge(Job.BUNDLES)
    s.jobs.merge(Job.HOME)
    s.commands.prepare.side_effect = WorkClosing('stopped')
    with pytest.raises(WorkClosing):
        list(s.dispatch.steps())
    s.commands.bundles.assert_not_called()
    s.commands.home.assert_not_called()
    assert s.jobs.retry[Job.FULL].failures == 0


def source_commands():
    commands = Mock(spec_set=['capturing', 'advance', 'repair', 'vibe', 'pending', 'start', 'musical', 'musical_pending'])
    for name in ('capturing', 'musical_pending'):
        getattr(commands, name).return_value = False
    commands.musical.return_value = True
    commands.vibe.return_value = True
    commands.pending.return_value = ['recording']
    return commands


def test_busy_sources_cannot_starve_recording_captures():
    commands, turns = source_commands(), SourceTurns()
    for _ in range(4):
        turns.capture(commands, 100)
    assert commands.start.call_args_list == [call(['recording'], 100)] * 2
    commands.musical.assert_called_once_with(100)
    commands.vibe.assert_called_once_with()


def test_busy_vibe_work_yields_to_recording_and_musical_source_turns():
    commands, turns = source_commands(), SourceTurns()
    for _ in range(5):
        turns.capture(commands, 100)
    assert [item[0] for item in commands.mock_calls if item[0] in ('musical', 'start', 'vibe')] == [
        'musical', 'start', 'vibe', 'start', 'musical']


def test_in_progress_capture_is_resumed_without_another_source_admission():
    commands, turns = source_commands(), SourceTurns()
    commands.capturing.return_value = True
    turns.capture(commands, 100)
    assert commands.mock_calls == [call.capturing(), call.advance()]
