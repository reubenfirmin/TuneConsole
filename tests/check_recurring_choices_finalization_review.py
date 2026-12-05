"""Exercise recurring evidence on the real scheduled choice-job path."""
import logging
from datetime import datetime, timezone
from threading import Event, get_ident
from types import SimpleNamespace

from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.core.recurring_choice_contract import SURFACE
from yt_playlist.core.store import Store
from yt_playlist.rec import recurring_choice_display, recurring_choices, recurring_vibe_selections
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.rec.worker_queue import Job

DAY = 86400
MORNING = datetime(2026, 10, 1, 7, tzinfo=timezone.utc).timestamp()


def scheduled_choices(store, monkeypatch, now, *, worker=None):
    owns_worker = worker is None
    if owns_worker:
        ctx = SimpleNamespace(store=store, client_provider=dict, now_fn=lambda: now,
                              logger=logging.getLogger(__name__))
        worker = RecWorker(ctx)
    work, finished = worker.work, Event()
    periodic, advance, finalize = worker._periodic, worker._advance, work.coordinator.finalize
    turns, publications, failures = [], [], []

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                work.coordinator.current, get_ident())

    def selected_periodic(name, callback, interval, delay):
        if name == 'recommendation grooming':
            def groom():
                turns.append(phase('normal scheduled grooming'))
                try:
                    return callback()
                except Exception as error:
                    failures.append((type(error).__name__, str(error)))
                    finished.set()
                    raise
                finally:
                    work.coordinator.cancel('rec: ' + name)
            periodic(name, groom, interval, delay)

    def observed_advance():
        turns.append(phase('normal pending dispatch'))
        result = advance()
        if result is None:
            finished.set()
        return result

    def observed_finalize(callback, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
            return callback(*values, **options)
        return finalize(publish, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(worker, 'enabled', True)
        for name in ('full_due', 'groups_due', 'bundles_due', 'tv_due'):
            scoped.setattr(MaintenanceCommands, name, lambda *_args, **_kwargs: False)
        scoped.setattr(worker.preparation, 'due', lambda *_args: False)
        scoped.setattr(worker.tasks, 'stories_due', lambda: False)
        scoped.setattr(worker.tasks, 'taste', lambda: False)
        scoped.setattr(worker.tasks, 'home', lambda: False)
        scoped.setattr(worker, '_poll_tv', lambda: False)
        scoped.setattr(worker, '_periodic', selected_periodic)
        scoped.setattr(worker, '_advance', observed_advance)
        scoped.setattr(work.coordinator, 'finalize', observed_finalize)
        try:
            worker.start_ticker()
            assert finished.wait(20), 'Normal scheduled choice preparation did not finish'
            assert work.wait(5)
            state = worker.jobs.retry[Job.CHOICES]
            return {'turns': turns, 'publications': publications, 'failures': failures,
                    'choice_retry': {'dirty': state.dirty, 'retry_at': state.retry_at}}
        finally:
            if owns_worker:
                worker.shutdown()
                worker.join(5)
                work.close_admission()
                work.coordinator.shutdown()
                assert work.coordinator.join(5)


def test_normal_scheduled_choices_retain_completed_report_after_failed_save_and_reopen(
        file_backed_store, monkeypatch, record_property, caplog):
    store = file_backed_store
    now = MORNING + 2 * DAY + 600
    # Controlled existing completed daily receipt and next model check. Keep
    # both actual due predicates and the recurring-choice admission unchanged.
    store.rec_proposals.put_proposals('choice_daily', {'schema': 1, 'at': now}, now)
    store.model_selection.schedule_daily(now + DAY, now)
    recurring_vibe_selections.record(store, 'relax', None, MORNING)
    recurring_vibe_selections.record(store, 'relax', 'relax', MORNING + DAY)
    assert MaintenanceCommands(store, lambda: now, None).choices_due()
    first_phases = scheduled_choices(store, monkeypatch, now)
    first = recurring_choices.publication(store)
    first_view = recurring_choice_display.view(store, now)
    record_property('first_publication', first)
    record_property('first_display', first_view)
    record_property('first_phases', first_phases)
    assert first and first['document']['vibe_selections']['choices'] == 2
    assert first['document']['vibe_selections']['days'] == 2
    assert first_view['sources']
    assert not MaintenanceCommands(store, lambda: now, None).choices_due()

    store.conn.close()
    reopened = Store(store._db_path)
    try:
        reopened.init_schema()
        assert recurring_choices.publication(reopened) == first
        assert recurring_choice_display.view(reopened, now) == first_view
        recurring_vibe_selections.record(reopened, 'energize', 'relax', now + 5)
        assert MaintenanceCommands(reopened, lambda: now + 10, None).choices_due()
        put = reopened.rec_proposals.put_proposals
        failed_writes = []

        def fail_after_write(surface, *args, **kwargs):
            result = put(surface, *args, **kwargs)
            if surface == SURFACE:
                failed_writes.append((reopened.conn.in_transaction,
                    reopened.conn.execute('PRAGMA query_only').fetchone()[0]))
                raise OSError('controlled recurring publication failure')
            return result

        with monkeypatch.context() as scoped:
            scoped.setattr(reopened.rec_proposals, 'put_proposals', fail_after_write)
            failed_phases = scheduled_choices(reopened, monkeypatch, now + 10)
        retained = recurring_choices.publication(reopened)
        record_property('failed_phases', failed_phases)
        record_property('failed_write_context', failed_writes)
        record_property('retained_publication', retained)
        assert failed_writes == [(True, 0)]
        assert retained == first
        assert recurring_choice_display.view(reopened, now + 10) == first_view
        assert len(recurring_vibe_selections.observations(reopened, MORNING - 1, now + 10)) == 3
    finally:
        reopened.conn.close()

    recovered = Store(store._db_path)
    try:
        recovered.init_schema()
        assert recurring_choices.publication(recovered) == first
        final_phases = scheduled_choices(recovered, monkeypatch, now + 11)
        final = recurring_choices.publication(recovered)
        rows = recurring_vibe_selections.observations(recovered, MORNING - 1, now + 11)
        final_view = recurring_choice_display.view(recovered, now + 11)
        record_property('entry_point', 'RecWorker.start_ticker -> actual recommendation-grooming registration -> actual choices_due -> PendingDispatch CHOICES -> recurring replay/publication -> ordinary display reader')
        record_property('recovered_publication', final)
        record_property('recovered_choice_dates', [(row.day, row.at) for row in rows])
        record_property('recovered_display', final_view)
        record_property('recovered_phases', final_phases)
        errors = [row.getMessage() for row in caplog.records if row.exc_info and row.levelno >= 30]
        record_property('worker_exceptions', errors)
        assert final['id'] > first['id']
        assert final['document']['at'] == now + 11
        assert final['document']['vibe_selections']['choices'] == 3
        assert final['document']['vibe_selections']['days'] == 3
        assert [row.at for row in rows] == [MORNING, MORNING + DAY, now + 5]
        assert final_view['sources']
        assert not MaintenanceCommands(recovered, lambda: now + 11, None).choices_due()
        for phases in (first_phases, failed_phases, final_phases):
            assert not phases['failures']
            assert phases['turns'] and all(row[1:3] == (1, True) for row in phases['turns'])
            assert phases['publications'] and all(row[1:3] == (0, True) for row in phases['publications'])
        assert errors == ['Daily listening evaluation failed; retaining previous report']
    finally:
        recovered.conn.close()
