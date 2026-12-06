"""Serialized manual and recurring synchronization, independent of HTTP and hosts."""
import inspect
from yt_playlist.core.activity import WorkClosing
from yt_playlist.core.worker_coordinator import Again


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
    def __init__(self, jobs, work, execution, *, due, state, enabled):
        self.jobs, self.work, self.execution = jobs, work, execution
        self.due, self.state, self.enabled = due, state, enabled
        self.last_connection = None
        self._active = None
        self._queued_manual = []

    def _stepping(self):
        coordinator = getattr(self.work, 'coordinator', None)
        return bool(coordinator is not None and coordinator.scheduled
                    and hasattr(self.work, 'schedule') and '_run' not in self.__dict__)

    @staticmethod
    def _supports_steps(execution):
        return inspect.isgeneratorfunction(getattr(type(execution), 'steps', None))

    def _finish_active(self):
        self._active = None
        if self._queued_manual and hasattr(self.work, 'schedule') and getattr(self.work, 'accepting', True):
            self.work.schedule('manual sync', self._continue_manual)

    def _advance(self, active):
        job, steps = active['job'], active['steps']
        try:
            next(steps)
            return Again(0)
        except StopIteration as finished:
            outcome = finished.value
            job.result, job.outcome, job.error = outcome.result, outcome.outcome, outcome.error
            job.done = True
            self._finish_active()
            return job
        except WorkClosing:
            steps.close()
            job.outcome = 'cancelled'
            job.done = True
            self._finish_active()
            return job
        except BaseException:
            steps.close()
            job.done = True
            self._finish_active()
            raise

    def _step_scheduled(self, expected_key):
        active = self._active
        if active is None or active['key'] != expected_key:
            return None
        try:
            release = self.work.admit(active['label'])
        except WorkClosing:
            active['steps'].close()
            active['job'].outcome = 'cancelled'
            active['job'].done = True
            self._active = None
            return None
        try:
            with self.work.entered(release):
                return self._advance(active)
        finally:
            release()

    def _continue_manual(self):
        if self._active is not None:
            if self._active['key'] != 'manual_sync':
                return None  # Active automatic sync wakes manual sync when it finishes.
            job = self._active['job']
            result = self.work.run_worker('manual_sync', self._step_scheduled, 'manual_sync', outcome=lambda: job)
            if isinstance(result, Again):
                return result
        if not self._queued_manual:
            return None
        job = self._queued_manual.pop(0)
        return self.work.run_worker('manual_sync', self._begin_manual, job, outcome=lambda: job)

    def _begin_manual(self, job):
        release = self.work.admit('manual sync')
        try:
            with self.work.entered(release):
                execution = self.execution()
                if self._stepping() and self._supports_steps(execution):
                    self._active = {'job': job, 'key': 'manual_sync', 'label': 'manual sync',
                                    'steps': execution.steps(job.events.append)}
                    result = self._advance(self._active)
                    if isinstance(result, Again):
                        return result
                    return Again(0) if self._queued_manual else result
                self._run(job, execution=execution)
                return Again(0) if self._queued_manual else job
        finally:
            release()

    def run(self, job, **options):
        key = 'library_sync' if options.get('automatic') else 'manual_sync'
        return self.work.run_worker(key, self._run_entry, job, outcome=lambda: job, **options)

    def _run_entry(self, job, **options):
        if self._stepping() and not options.get('automatic'):
            if self._active is not None:
                self._queued_manual.append(job)
                self.work.schedule('manual sync', self._continue_manual)
                return
            execution = self.execution()
            if self._supports_steps(execution):
                self._active = {'job': job, 'key': 'manual_sync', 'label': 'manual sync',
                                'steps': execution.steps(job.events.append, **options)}
                result = self._advance(self._active)
                if isinstance(result, Again):
                    self.work.schedule('manual sync', self._continue_manual)
                return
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
            job.done = True

    def start(self):
        job = self.jobs.create(kind='library')
        try:
            if hasattr(self.work, 'schedule'):
                if not getattr(self.work, 'accepting', True):
                    raise WorkClosing('TuneConsole is closing. Please wait.')
                self._queued_manual.append(job)
                self.work.schedule('manual sync', self._continue_manual)
            else:
                self.work.start_worker(self.run, args=(job,))
        except BaseException:
            if job in self._queued_manual:
                self._queued_manual.remove(job)
            job.outcome, job.done = 'failed', True
            raise
        return job

    def tick(self, *, configured, connected, connection, max_age_s):
        # Manual sync and recurring sync both run on the sole coordinator. Do
        # not restore a sync mutex or a separate runner: admission accounts for
        # shutdown, while the coordinator alone decides execution order.
        if self._active is not None:
            if self._active['key'] != 'library_sync':
                return None
            job = self._active['job']
            return self.work.run_worker('library_sync', self._step_scheduled, 'library_sync', outcome=lambda: job)
        return self.work.run_worker('library_sync', self._tick, configured=configured,
            connected=connected, connection=connection, max_age_s=max_age_s, skip_empty=True)

    def _tick(self, *, configured, connected, connection, max_age_s):
        release = self.work.admit('automatic sync')
        try:
            if not self.enabled() or not configured or not connected:
                return
            retry_now = connection is not None and connection != self.last_connection
            if not self.due(max_age_s, retry_now=retry_now):
                self.last_connection = connection
                return
            job = self.jobs.create(kind='library')
            with self.work.entered(release):
                self.last_connection = connection
                execution = self.execution()
                if self._stepping() and self._supports_steps(execution):
                    self._active = {'job': job, 'key': 'library_sync', 'label': 'automatic sync',
                                    'steps': execution.steps(job.events.append, automatic=True,
                                                             retry_now=retry_now, max_age_s=max_age_s)}
                    return self._advance(self._active)
                self._run(job, execution=execution, automatic=True, retry_now=retry_now, max_age_s=max_age_s)
            return job
        finally:
            release()

    def current(self):
        return self.jobs.find_active_library()

    def recent(self):
        job = self.jobs.latest('library', None)
        if job:
            return {'events': [event for _, event in job.events.since(0)[1]], 'outcome': job.outcome}
        return recent_result(self.state())
