"""Observable scheduling and writer handoff contracts."""
from contextvars import ContextVar
from yt_playlist.core import sqlite as sqlite3
import threading

import pytest

from yt_playlist.core.worker_coordinator import (
    Again, CUSTOM_COMMAND, EVIDENCE, INTERACTIVE, URGENT, WorkerCoordinator, WorkerPublication, dispatch_finalizer, finalize,
)


@pytest.fixture
def coordinator():
    coordinator = WorkerCoordinator()
    yield coordinator
    coordinator.shutdown()
    assert coordinator.join(5)


def test_frontend_runs_while_worker_computes_and_precedes_next_step(coordinator):
    entered, finish_step = threading.Event(), threading.Event()
    observed, threads = [], set()
    writer_threads = []

    def first():
        threads.add(threading.get_ident())
        observed.append('first')
        entered.set()
        assert finish_step.wait(5)
        return Again(0)

    def next_step():
        threads.add(threading.get_ident())
        observed.append('second')

    # Replace the next callback while the first turn is running, just as a
    # resumable domain worker keeps its next unit of useful work.
    running = coordinator.submit(first, key='long job')
    assert entered.wait(5)
    following = coordinator.submit(next_step, key='long job')
    def user():
        writer_threads.append(threading.get_ident())
        observed.append('user')

    urgent = coordinator.submit(user, priority=URGENT)
    urgent.result(5)
    assert not running.done()
    finish_step.set()
    running.result(5)
    urgent.result(5)
    following.result(5)
    assert observed == ['first', 'user', 'second']
    assert not threads.intersection(writer_threads)


def test_checkpoint_services_user_before_background_job_finishes(coordinator):
    entered, release = threading.Event(), threading.Event()
    observed = []

    def background():
        observed.append('before')
        entered.set()
        assert release.wait(5)
        coordinator.checkpoint()
        observed.append('after')

    background_result = coordinator.submit(background)
    assert entered.wait(5)
    user_result = coordinator.submit(lambda: observed.append('user'), priority=URGENT)
    user_result.result(5)
    release.set()
    background_result.result(5)
    assert observed == ['before', 'user', 'after']


def test_handoff_rejects_open_transaction(coordinator, store):
    coordinator.writer = store

    def background():
        store.conn.execute('BEGIN')
        try:
            with pytest.raises(RuntimeError, match='transaction'):
                coordinator.checkpoint()
        finally:
            store.conn.rollback()

    coordinator.submit(background).result(5)


def test_named_wake_coalesces_and_advances_due_time(coordinator):
    seen = []
    waiting = coordinator.submit(lambda: seen.append('run'), key='poll', delay=60)
    woken = coordinator.submit(lambda: pytest.fail('duplicate turn'), key='poll')
    assert waiting is woken
    waiting.result(5)
    assert seen == ['run']


def test_finalizer_repeat_returns_to_reader_without_replaying_publication(coordinator):
    calculations, publications = [], []
    completed = threading.Event()

    def publish(number):
        publications.append(number)
        return Again(0) if number == 1 and publications.count(1) == 1 else None

    def calculate():
        number = len(calculations) + 1
        calculations.append(number)
        result = finalize(publish, number)
        if number == 2:
            completed.set()
        return result

    coordinator.submit(calculate, key='iterative calculation').result(5)
    assert completed.wait(5)
    assert calculations == [1, 2]
    assert publications == [1, 2]


def test_named_parallel_wake_waits_for_its_running_turn(coordinator):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def step():
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
            return Again(0)

    first = coordinator.submit(step, key='parallel monitor', parallel=True)
    assert entered.wait(5)
    second = coordinator.submit(step, key='parallel monitor', parallel=True)
    try:
        # Another independent calculation can use the second reader. The older
        # queued wake must wait for its own generator, not consume that slot.
        coordinator.submit(lambda: 'independent', parallel=True).result(5)
        assert calls == [1]
        assert not second.running()
    finally:
        release.set()
    first.result(5)
    second.result(5)
    assert calls == [1, 2]


def test_explicit_independent_calculations_keep_evidence_and_frontend_capacity(coordinator):
    entered = [threading.Event(), threading.Event()]
    release = threading.Event()

    def held(index):
        entered[index].set()
        assert release.wait(5)

    first = coordinator.submit(lambda: held(0), parallel=True)
    second = coordinator.submit(lambda: held(1), parallel=True)
    try:
        assert all(event.wait(5) for event in entered)
        assert coordinator.submit(lambda: finalize(lambda: 'evidence'),
                                  priority=EVIDENCE).result(5) == 'evidence'
        assert coordinator.call(lambda: 'frontend') == 'frontend'
        assert not first.done() and not second.done()
    finally:
        release.set()
    first.result(5)
    second.result(5)


def test_explicit_user_calculation_reads_with_all_background_capacity_held(coordinator, file_backed_store):
    from yt_playlist.core.db_reads import read_sql_snapshot
    from yt_playlist.core.read_role import is_background_read

    coordinator.writer = file_backed_store
    entered = [threading.Event() for _ in range(5)]
    release = threading.Event()
    threads, written = [], []

    def held(index, background):
        assert is_background_read() is background
        # Exercise connection admission, not just executor availability. The
        # two stream jobs and evidence drain retain all three background reads.
        with read_sql_snapshot(file_backed_store) as reader:
            assert reader.execute('SELECT 1').fetchone()[0] == 1
            assert file_backed_store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
            threads.append(threading.get_ident())
            entered[index].set()
            assert release.wait(10)

    workers = [coordinator.submit(lambda index=index: held(index, True), parallel=True)
               for index in range(2)]
    workers.append(coordinator.submit(lambda: held(2, True), priority=EVIDENCE))
    try:
        assert all(event.wait(5) for event in entered[:3])
        script = coordinator.submit(lambda: held(4, False), priority=CUSTOM_COMMAND)
        assert entered[4].wait(5)
        user = coordinator.submit(lambda: held(3, False), priority=INTERACTIVE)
        assert entered[3].wait(5)
        # The user lane remains bounded at one. Foreground mutations still
        # run on the original sole writer, in their arrival order.
        following = coordinator.submit(lambda: 'next calculation', priority=INTERACTIVE)
        writes = [coordinator.submit(lambda number=number: written.append(
            (number, threading.get_ident())), priority=URGENT) for number in range(3)]
        for write in writes:
            write.result(5)
        assert [number for number, _ in written] == [0, 1, 2]
        assert not set(threads).intersection(thread for _, thread in written)
        assert not following.running()
        assert all(not worker.done() for worker in [*workers, script])
    finally:
        release.set()
    for worker in [*workers, script, user]:
        worker.result(5)
    assert following.result(5) == 'next calculation'


def test_handoff_rejects_connection_lock_even_without_a_transaction(coordinator, store):
    coordinator.writer = store
    lock = store._connection_lock

    def background():
        with lock, pytest.raises(RuntimeError, match='connection lock'):
            coordinator.checkpoint()
        coordinator.checkpoint()

    coordinator.submit(background).result(5)


def test_background_reads_are_independent_and_only_finalize_can_write(coordinator, file_backed_store):
    store = file_backed_store
    coordinator.writer = store
    raw = store.conn
    store.settings.set_setting('phase-test', 'before')

    def background():
        assert store.conn is not raw
        assert store.settings.get_setting('phase-test') == 'before'
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            store.conn.execute("INSERT INTO settings(key,value) VALUES('forbidden','value')")
        with pytest.raises(RuntimeError, match='requires a reader'):
            raw.execute('SELECT 1')
        from yt_playlist.core.db_context import _REQUEST_READ
        scope = _REQUEST_READ.get()
        assert scope is not None and scope._view is not None
        finalize(store.settings.set_setting, 'phase-test', 'published')
        # finalize() releases the borrowed reader so the next read re-acquires
        # a fresh committed view (reusing a pooled connection is expected).
        assert scope._view is None
        assert store.conn is not raw
        assert store.settings.get_setting('phase-test') == 'published'

    coordinator.submit(background).result(5)
    assert store.settings.get_setting('phase-test') == 'published'


def test_finalize_rolls_back_unfinished_writes_and_releases_capability(coordinator, file_backed_store):
    store = file_backed_store
    coordinator.writer = store

    def unfinished():
        store.conn.execute("INSERT INTO settings(key,value) VALUES('unfinished','value')")

    def background():
        with pytest.raises(RuntimeError, match='unfinished transaction'):
            finalize(unfinished)
        assert store.conn is not store._connection
        assert store.settings.get_setting('unfinished') is None
        finalize(store.settings.set_setting, 'finished', 'value')

    coordinator.submit(background).result(5)
    assert store.settings.get_setting('unfinished') is None
    assert store.settings.get_setting('finished') == 'value'


@pytest.mark.parametrize('fail', [False, True])
def test_frontend_domain_saves_share_the_actions_atomic_transaction(coordinator, file_backed_store, fail):
    from yt_playlist.core.db_writes import atomic_write

    store = file_backed_store
    coordinator.writer = store

    def save():
        with atomic_write(store):
            store.settings.set_setting('first-save', 'first')
            store.settings.set_setting('second-save', 'second')
            if fail:
                raise ValueError('Cancel whole action')

    result = coordinator.submit(save, priority=URGENT)
    if fail:
        with pytest.raises(ValueError, match='whole action'):
            result.result(5)
    else:
        result.result(5)
    assert not store.conn.in_transaction
    assert store.settings.get_setting('first-save') == (None if fail else 'first')
    assert store.settings.get_setting('second-save') == (None if fail else 'second')


def test_dispatched_publication_returns_while_writer_busy_and_drains_on_shutdown(
        coordinator, file_backed_store):
    store = file_backed_store
    coordinator.writer = store
    reading, writer_entered, release = (threading.Event() for _ in range(3))
    phases = []

    def write():
        writer_entered.set()
        assert release.wait(10)

    def publish():
        phases.append((threading.get_ident(), store.conn.execute('PRAGMA query_only').fetchone()[0]))
        store.settings.set_setting('dispatched-result', 'saved')

    def calculate():
        reader_thread = threading.get_ident()
        reading.set()
        assert writer_entered.wait(5)
        return reader_thread, dispatch_finalizer(publish)

    calculation = coordinator.submit(calculate)
    assert reading.wait(5)
    writer = coordinator.submit(write, priority=URGENT)
    try:
        reader_thread, publication = calculation.result(5)
        assert not writer.done() and not publication.done()
        coordinator.shutdown()
    finally:
        release.set()
    writer.result(5)
    publication.result(5)
    assert coordinator.join(5)
    assert phases == [(coordinator._thread.ident, 0)]
    assert phases[0][0] != reader_thread
    assert store.settings.get_setting('dispatched-result') == 'saved'


def test_urgent_write_interrupts_compute_without_discarding_completed_result(coordinator, file_backed_store):
    store = file_backed_store
    coordinator.writer = store
    store.settings.set_setting('calculation-input', 'captured')
    observed = []

    def background():
        captured = store.settings.get_setting('calculation-input')
        command = coordinator.submit(
            lambda: (store.settings.set_setting('calculation-input', 'new evidence'), observed.append('user')),
            priority=URGENT)
        command.result(5)
        assert store.conn is not store._connection
        finalize(store.settings.set_setting, 'calculation-output', captured)
        observed.append('published')
        assert store.settings.get_setting('calculation-input') == 'new evidence'

    coordinator.submit(background).result(5)
    assert observed == ['user', 'published']
    assert store.settings.get_setting('calculation-output') == 'captured'


def test_finalize_rejects_provider_work_before_dispatch(coordinator, file_backed_store):
    from yt_playlist.integrations.base import RateLimiter
    coordinator.writer = file_backed_store

    def background():
        with pytest.raises(RuntimeError, match='Provider work is forbidden'):
            finalize(RateLimiter(0).wait)
        with pytest.raises(RuntimeError, match='forbidden inside worker finalize'):
            finalize(coordinator.checkpoint)

    coordinator.submit(background).result(5)


def test_finalize_cannot_export_deferred_work(coordinator, file_backed_store):
    coordinator.writer = file_backed_store

    async def asynchronous():
        pytest.fail('Deferred finalizer ran')

    def generator():
        pytest.fail('Deferred finalizer ran')
        yield

    def background():
        for target in (asynchronous, generator, lambda: asynchronous(), lambda: generator()):
            with pytest.raises(TypeError, match='must be synchronous'):
                finalize(target)
            assert file_backed_store.conn is not file_backed_store._connection

    coordinator.submit(background).result(5)


def test_playlist_ingestion_matches_before_publication(coordinator, file_backed_store, monkeypatch):
    """Normal playlist producers must not move catalog matching into finalize."""
    store = file_backed_store
    coordinator.writer = store
    match = store.tracks.associate_local_metadata
    matched = []

    def associate(*args, **kwargs):
        assert store.conn is not store._connection
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        matched.append(True)
        return match(*args, **kwargs)

    monkeypatch.setattr(store.tracks, 'associate_local_metadata', associate)
    tracks = [{'videoId': f'phase-{n}', 'title': f'Song {n}', 'artist': 'Artist'} for n in range(3)]

    def background():
        playlist = store.playlists.create_video_playlist('Prepared playlist', tracks[:1], now=10)
        store.playlists.append_video_tracks(playlist, tracks[1:2])
        store.playlists.append_video_tracks_once(playlist, tracks[2:], 'prepared-append')
        imported = store.playlists.save_import_selection('Prepared import', list(enumerate(tracks)),
            new_slots={0, 1, 2}, account_id=None, creation_key='prepared-import', now=11)
        return playlist, imported

    playlists = coordinator.submit(background).result(10)
    assert matched
    for playlist in playlists:
        assert [item['primary_video_id'] for item in store.playlists.device_playlist(playlist)['entries']] == [
            track['videoId'] for track in tracks]


def test_shutdown_drains_admitted_user_commands_and_cancels_background(coordinator):
    entered, release = threading.Event(), threading.Event()
    started = coordinator.submit(lambda: (entered.set(), release.wait(5)))
    assert entered.wait(5)
    background = coordinator.submit(lambda: pytest.fail('background ran after shutdown'))
    user = coordinator.submit(lambda: 'confirmed', priority=URGENT)
    coordinator.shutdown()
    release.set()
    started.result(5)
    assert user.result(5) == 'confirmed'
    assert background.cancelled()


def test_request_and_paused_worker_context_do_not_leak_into_commands(coordinator):
    context = ContextVar('test_request_context', default='clean')
    context.set('request reader')

    def background():
        assert context.get() == 'clean'
        context.set('worker cancellation')
        result = coordinator.submit(context.get, priority=URGENT)
        coordinator.checkpoint()
        assert result.result() == 'clean'
        assert context.get() == 'worker cancellation'

    coordinator.submit(background).result(5)


def test_user_commands_finish_before_another_user_command(coordinator):
    observed = []

    def first():
        following = coordinator.submit(lambda: observed.append('second'), priority=URGENT)
        coordinator.checkpoint()
        assert not following.done()
        observed.append('first finished')
        return following

    following = coordinator.submit(first, priority=URGENT).result(5)
    following.result(5)
    assert observed == ['first finished', 'second']


def test_evidence_persists_while_calculation_is_still_reading(coordinator, file_backed_store):
    store = file_backed_store
    coordinator.writer = store
    reading, release = threading.Event(), threading.Event()
    threads = {}

    def calculate():
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        threads['calculation'] = threading.get_ident()
        reading.set()
        assert release.wait(5)

    def evidence():
        threads['evidence'] = threading.get_ident()
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1

        def publish():
            threads['writer'] = threading.get_ident()
            store.settings.set_setting('test-evidence', 'saved')

        finalize(publish)

    try:
        calculation = coordinator.submit(calculate)
        assert reading.wait(5)
        coordinator.submit(evidence, priority=EVIDENCE).result(5)
        assert not calculation.done()
        assert store.settings.get_setting('test-evidence') == 'saved'
        assert len(set(threads.values())) == 3
    finally:
        release.set()


def test_frontend_precedes_queued_finalizer_on_the_same_writer(coordinator, file_backed_store):
    coordinator.writer = file_backed_store
    entered, release = threading.Event(), threading.Event()
    preparing, calculate = threading.Event(), threading.Event()
    observed = []

    def foreground():
        entered.set()
        assert release.wait(5)

    def publish():
        assert coordinator.writing
        observed.append('worker finalizer')

    try:
        def prepare():
            preparing.set()
            assert calculate.wait(5)
            return finalize(publish)

        worker = coordinator.submit(prepare)
        assert preparing.wait(5)
        current = coordinator.submit(foreground, priority=URGENT)
        assert entered.wait(5)
        calculate.set()
        with coordinator._condition:
            assert coordinator._condition.wait_for(
                lambda: any(isinstance(turn, WorkerPublication) for turn in coordinator._turns.values()), 5)
        following = coordinator.submit(lambda: observed.append('frontend write'), priority=URGENT)
        release.set()
        current.result(5)
        following.result(5)
        worker.result(5)
        assert observed == ['frontend write', 'worker finalizer']
    finally:
        calculate.set()
        release.set()


def test_wake_brings_sleeping_and_running_repeating_jobs_forward_and_ignores_cancelled(coordinator):
    ran = []
    entered, release = threading.Event(), threading.Event()

    def job():
        ran.append(len(ran))
        if len(ran) == 1:
            entered.set()
            assert release.wait(5)

    try:
        coordinator.submit(job, key='wake-target', interval=60.0)
        assert entered.wait(5)
        # Waking while running records a rerun at delay=0 after this turn completes.
        assert coordinator.wake('wake-target') is True
        release.set()
        with coordinator._condition:
            assert coordinator._condition.wait_for(lambda: len(ran) >= 2, 5)
        # Now sleeping for 60s; waking brings turn.due forward immediately.
        assert coordinator.wake('wake-target') is True
        with coordinator._condition:
            assert coordinator._condition.wait_for(lambda: len(ran) >= 3, 5)
        coordinator.cancel('wake-target')
        assert coordinator.wake('wake-target') is False
        assert 'wake-target' not in coordinator._turns
    finally:
        release.set()


def test_ui_driven_mutations_run_once_without_repeating_on_again(coordinator):
    calls = []

    def one_shot():
        calls.append(True)
        return Again(0)

    assert coordinator.submit_mutation(one_shot, name='ui step').result(5) == Again(0)
    assert coordinator.call(one_shot, name='ui call') == Again(0)
    assert coordinator.submit(one_shot, priority=URGENT).result(5) == Again(0)
    coordinator.submit(lambda: 'idle').result(5)
    assert len(calls) == 3

    with pytest.raises(ValueError, match='intervals or parallel'):
        coordinator.submit(one_shot, priority=URGENT, interval=1.0)
    with pytest.raises(ValueError, match='intervals or parallel'):
        coordinator.submit(one_shot, priority=URGENT, parallel=True)
