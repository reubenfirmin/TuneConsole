"""Serialized manual and recurring synchronization, independent of HTTP and hosts."""
import inspect
import threading
from yt_playlist.core.activity import step_turn, WorkClosing, check_stopping
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.core.worker_coordinator import Again, BACKGROUND


def recent_result(result):
    events = []
    for account in result.get('accounts', {}).values():
        resources = account.get('resources', {})
        titles = {p['playlistId']: p.get('title', p['playlistId'])
                  for p in resources.get('playlist_listing', {}).get('entries', [])}
        for name, resource in resources.items():
            events.append({'type': 'info', 'text': f"{account.get('label', '')}: "
                f"{name.replace('_', ' ')} — {resource['status']}. {resource.get('message', '')}"})
            for key, item in resource.get('items', {}).items():
                events.append({'type': 'info' if item['status'] == 'complete' else 'err',
                    'text': f"{titles.get(key, key)}: {item['status']}. {item.get('message', '')}"})
    for name, resource in result.get('resources', {}).items():
        events.append({'type': 'info', 'text': f"{name.replace('_', ' ')} — "
            f"{resource['status']}. {resource.get('message', '')}"})
    return {'events': events, 'outcome': result.get('status')}


class SyncCommands:
    def __init__(self, jobs, work, execution, *, due, state, enabled, on_change=None):
        self.jobs, self.work, self.execution = jobs, work, execution
        self.due, self.state, self.enabled, self.on_change = due, state, enabled, on_change
        self.last_connection = None
        self._lock = threading.RLock()
        self._active = None
        self._queued_manual = []
        self._running_step = False

    def _stepping(self):
        coordinator = getattr(self.work, 'coordinator', None)
        return bool(coordinator is not None and coordinator.scheduled
                    and hasattr(self.work, 'schedule') and '_run' not in self.__dict__)

    @staticmethod
    def _supports_steps(execution):
        return inspect.isgeneratorfunction(getattr(type(execution), 'steps', None))

    def _notify_change(self):
        if callable(self.on_change):
            try:
                self.on_change()
            except Exception:
                pass

    def _finish_job(self, job, *, outcome=None, result=None, error=None):
        if outcome is not None:
            job.outcome = outcome
        if result is not None:
            job.result = result
        if error is not None:
            job.error = error
        job.done = True
        self._notify_change()

    @staticmethod
    def _close_cancelled(job, release, steps=None, on_done=None):
        try:
            if steps is not None:
                steps.close()
        finally:
            job.outcome = 'cancelled'
            job.done = True
            if callable(on_done):
                on_done()
            release()

    def _clear_active(self, active):
        with self._lock:
            if self._active is active:
                self._active = None

    def _cancel_queued_manual(self):
        with self._lock:
            queued = list(self._queued_manual)
            self._queued_manual.clear()
        for entry in queued:
            self._close_cancelled(entry['job'], entry['release'], on_done=self._notify_change)

    def _cancel_pending(self):
        with self._lock:
            if self._running_step:
                return
            active = self._active
            self._active = None
            queued = list(self._queued_manual)
            self._queued_manual.clear()
        if active is not None:
            self._close_cancelled(active['job'], active['release'], active['steps'], on_done=self._notify_change)
        for entry in queued:
            self._close_cancelled(entry['job'], entry['release'], on_done=self._notify_change)

    def _schedule_continuation(self):
        # Continuation turns belong to already-admitted SyncJobs, so they submit
        # directly to the coordinator rather than Activity.schedule (which drops
        # un-admitted turns once admission closes for restart, idle or shutdown).
        try:
            future = self.work.coordinator.submit(
                self._continue_admitted, name='sync step', key='sync step', priority=BACKGROUND)
        except RuntimeError:
            self._cancel_pending()
            return None
        if not getattr(future, '_sync_cancel_bound', False):
            future._sync_cancel_bound = True
            future.add_done_callback(lambda f: self._cancel_pending() if f.cancelled() else None)
        return future

    def _advance(self, active):
        job, steps, release = active['job'], active['steps'], active['release']
        try:
            check_stopping()
            more, result = step_turn(steps)
            if more:
                return result
            self._finish_job(job, outcome=result.outcome, result=result.result, error=result.error)
            self._clear_active(active)
            release()
            return job
        except WorkClosing:
            try:
                steps.close()
            finally:
                self._finish_job(job, outcome='cancelled')
                self._clear_active(active)
                release()
            return job
        except BaseException:
            try:
                steps.close()
            finally:
                self._finish_job(job)
                self._clear_active(active)
                release()
            raise

    def _run_active_step(self, active):
        job, release = active['job'], active['release']
        with self.work.entered(release), work_span(active['label']):
            result = self.work.run_worker(active['key'], self._advance, active, outcome=lambda: job)
        return isinstance(result, Again)

    def _begin_manual_step(self, job, release):
        try:
            check_stopping()
        except WorkClosing:
            self._finish_job(job, outcome='cancelled')
            release()
            return job
        try:
            execution = self.execution()
        except BaseException:
            self._finish_job(job)
            release()
            raise
        if self._stepping() and self._supports_steps(execution):
            active = {'job': job, 'key': 'manual_sync', 'label': 'manual sync',
                      'release': release, 'steps': execution.steps(job.events.append)}
            with self._lock:
                self._active = active
            return self._advance(active)
        try:
            self._run(job, execution=execution)
            return job
        finally:
            release()

    def _start_manual_entry(self, entry):
        job, release = entry['job'], entry['release']
        with self.work.entered(release), work_span('manual sync'):
            result = self.work.run_worker('manual_sync', self._begin_manual_step, job, release,
                                          outcome=lambda: job)
        return isinstance(result, Again)

    def _continue_admitted(self):
        with self._lock:
            if self._active is not None:
                active = self._active
                self._running_step = True
                mode = 'active'
            elif self._queued_manual:
                entry = self._queued_manual.pop(0)
                self._running_step = True
                mode = 'manual'
            else:
                return None
        need_more = False
        try:
            if mode == 'active':
                need_more = self._run_active_step(active)
            else:
                need_more = self._start_manual_entry(entry)
        finally:
            with self._lock:
                self._running_step = False
                has_more = self._active is not None or bool(self._queued_manual)
        if getattr(self.work, 'closing_reason', None) == 'shutdown' and self._active is None:
            self._cancel_queued_manual()
            return None
        if need_more or has_more:
            self._schedule_continuation()
        return None

    def run(self, job, **options):
        key = 'library_sync' if options.get('automatic') else 'manual_sync'
        return self.work.run_worker(key, self._run_entry, job, outcome=lambda: job, **options)

    def _run_entry(self, job, **options):
        self._run(job, **options)

    def _run(self, job, *, execution=None, **options):
        try:
            outcome = (execution or self.execution()).run(job.events.append, **options)
            job.result, job.outcome, job.error = outcome.result, outcome.outcome, outcome.error
        except WorkClosing:
            # The attempt's durable checkpoints remain available for resuming.
            # Only this job ends; shutdown cancellation is not a worker failure.
            job.outcome = 'cancelled'
        finally:
            self._finish_job(job)

    def start(self):
        job = self.jobs.create(kind='library')
        self._notify_change()
        release = None
        entry = None
        try:
            if hasattr(self.work, 'coordinator') and hasattr(self.work, 'schedule'):
                release = self.work.admit('manual sync')
                entry = {'job': job, 'release': release}
                with self._lock:
                    self._queued_manual.append(entry)
                if self._schedule_continuation() is None:
                    raise WorkClosing('TuneConsole is closing. Please wait.')
            else:
                self.work.start_worker(self.run, args=(job,))
        except BaseException:
            if entry is not None:
                with self._lock:
                    if entry in self._queued_manual:
                        self._queued_manual.remove(entry)
            if not job.done:
                self._finish_job(job, outcome='failed')
                if release is not None:
                    release()
            raise
        return job

    def tick(self, *, configured, connected, connection, max_age_s):
        # Manual sync and recurring sync both run on the sole coordinator. Do
        # not restore a sync mutex or a separate runner: admission accounts for
        # shutdown, while the coordinator alone decides execution order.
        with self._lock:
            if self._active is not None or self._queued_manual:
                return None
        return self.work.run_worker('library_sync', self._tick, configured=configured,
            connected=connected, connection=connection, max_age_s=max_age_s, skip_empty=True)

    def _tick(self, *, configured, connected, connection, max_age_s):
        release = self.work.admit('automatic sync')
        handoff = False
        try:
            if not self.enabled() or not configured or not connected:
                return
            retry_now = connection is not None and connection != self.last_connection
            if not self.due(max_age_s, retry_now=retry_now):
                self.last_connection = connection
                return
            with self._lock:
                if self._active is not None or self._queued_manual:
                    return
            job = self.jobs.create(kind='library')
            self._notify_change()
            with self.work.entered(release):
                self.last_connection = connection
                execution = self.execution()
                if self._stepping() and self._supports_steps(execution):
                    active = {'job': job, 'key': 'library_sync', 'label': 'automatic sync',
                              'release': release,
                              'steps': execution.steps(job.events.append, automatic=True,
                                                       retry_now=retry_now, max_age_s=max_age_s)}
                    with self._lock:
                        self._active = active
                        self._running_step = True
                    handoff = True
                    try:
                        result = self._advance(active)
                    finally:
                        with self._lock:
                            self._running_step = False
                    if isinstance(result, Again):
                        self._schedule_continuation()
                        return None
                    return result
                self._run(job, execution=execution, automatic=True, retry_now=retry_now, max_age_s=max_age_s)
            return job
        finally:
            if not handoff:
                release()

    def current(self):
        return self.jobs.find_active_library()

    def recent(self):
        job = self.jobs.latest('library', None)
        if job:
            return {'events': [event for _, event in job.events.since(0)[1]], 'outcome': job.outcome}
        return recent_result(self.state())
