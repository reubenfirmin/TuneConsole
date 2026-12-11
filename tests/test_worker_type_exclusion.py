"""A worker type cannot calculate and publish concurrently, across any runs."""
import threading

import pytest

from yt_playlist.core.activity import Activity
from yt_playlist.core.worker_coordinator import EVIDENCE, dispatch_finalizer, finalize
from yt_playlist.rec.worker_queue import Job


@pytest.fixture
def activity():
    work = Activity()
    yield work
    work.coordinator.shutdown()
    assert work.coordinator.join(5)


@pytest.mark.parametrize('entry', ['start_worker', 'worker_run'])
def test_async_save_waits_for_its_type_without_blocking_other_work(activity, entry):
    reading, queued, release, published = (threading.Event() for _ in range(4))
    publications = []

    def publish():
        assert not reading.is_set()
        published.set()

    def calculate():
        reading.set()
        publications.append(dispatch_finalizer(publish))
        queued.set()
        assert release.wait(5)
        reading.clear()

    def scoped():
        with activity.worker_run('stories'):
            calculate()

    calculation = (activity.start_worker(calculate, worker='stories') if entry == 'start_worker'
                   else activity.start_worker(scoped))
    try:
        assert queued.wait(5)
        # A deferred finalizer must not occupy the writer or block another type.
        assert activity.command(lambda: 'foreground') == 'foreground'
        def other():
            assert reading.is_set()
            finalize(lambda: None)
        activity.schedule('other', lambda: activity.run_worker('playback_feedback', other),
                          priority=EVIDENCE).result(5)
        assert not published.is_set()
    finally:
        release.set()
    calculation.result(5)
    publications[0].result(5)
    assert published.is_set()


def test_async_save_waits_for_a_different_run_of_the_same_type(activity):
    queued, second_reading, release_first, release_second = (threading.Event() for _ in range(4))
    published, publications = threading.Event(), []

    def first():
        publications.append(dispatch_finalizer(published.set))
        queued.set()
        assert release_first.wait(5)

    def second():
        second_reading.set()
        assert release_second.wait(5)

    first_run = activity.start_worker(first, worker=Job.STORIES)
    try:
        assert queued.wait(5)
        second_run = activity.schedule('another stories run',
            lambda: activity.run_worker('stories', second), priority=EVIDENCE)
        assert second_reading.wait(5)
        release_first.set()
        first_run.result(5)
        assert activity.command(lambda: 'foreground') == 'foreground'
        assert not published.is_set()
        # Admitted saves still drain after shutdown; the running reader finishes.
        activity.coordinator.shutdown()
    finally:
        release_first.set()
        release_second.set()
    second_run.result(5)
    publications[0].result(5)
    assert published.is_set()


def test_new_reader_waits_for_an_earlier_finalizer_of_the_same_type(activity, monkeypatch):
    ready, enter_scope, writing, release, waiting, read = (threading.Event() for _ in range(6))
    publications, reader_thread = [], []
    condition = activity.coordinator._condition
    wait_for = condition.wait_for

    def observe_wait(predicate, timeout=None):
        if reader_thread and threading.get_ident() == reader_thread[0] and writing.is_set():
            waiting.set()
        return wait_for(predicate, timeout)

    monkeypatch.setattr(condition, 'wait_for', observe_wait)

    def later_reader():
        reader_thread.append(threading.get_ident())
        ready.set()
        assert enter_scope.wait(5)
        def calculate():
            assert not writing.is_set()
            read.set()
        activity.run_worker('stories', calculate)

    def publish():
        writing.set()
        assert release.wait(5)
        writing.clear()

    later = activity.schedule('later reader', later_reader, priority=EVIDENCE)
    try:
        assert ready.wait(5)
        activity.start_worker(lambda: publications.append(dispatch_finalizer(publish)),
                              worker='stories').result(5)
        assert writing.wait(5)
        enter_scope.set()
        assert waiting.wait(5)
        assert not read.is_set()
    finally:
        enter_scope.set()
        release.set()
    later.result(5)
    publications[0].result(5)
    assert read.is_set()


@pytest.mark.parametrize('fail', [False, True])
def test_sync_handoff_yields_nested_types_and_restores_them_after_failure(activity, fail):
    coordinator = activity.coordinator

    def publish():
        assert coordinator.writing
        assert not coordinator._worker_readers['stories']
        assert not coordinator._worker_readers['home']
        assert coordinator._worker_writers == {'home', 'stories'}
        if fail:
            raise ValueError('publication failed')

    def calculate():
        with activity.worker_run('stories'):
            if fail:
                with pytest.raises(ValueError, match='publication failed'):
                    finalize(publish)
            else:
                finalize(publish)
            assert not coordinator._worker_writers
            assert coordinator._worker_readers['stories'] == 1
            assert coordinator._worker_readers['home'] == 1

    activity.start_worker(calculate, worker='home').result(5)
    assert not any(coordinator._worker_readers.values())
    assert not coordinator._worker_writers
    assert activity.command(lambda: 'foreground') == 'foreground'


def test_writer_rejects_inline_calculation_of_a_type_that_is_reading(activity):
    entered, release = threading.Event(), threading.Event()
    run = activity.start_worker(lambda: (entered.set(), release.wait(5)), worker='stories')
    try:
        assert entered.wait(5)
        with pytest.raises(RuntimeError, match='stories is still reading'):
            activity.command(lambda: activity.run_worker('stories', lambda: pytest.fail('overlap')))
        assert activity.command(lambda: 'foreground') == 'foreground'
    finally:
        release.set()
    run.result(5)
    assert activity.command(lambda: activity.run_worker('stories', lambda: 7)) == 7
