"""Run the selected Spotify import and retain its actual results."""
from contextlib import contextmanager
import time

from yt_playlist.core.work_budget import WorkClosing, check_stopping
from yt_playlist.core.worker_coordinator import Again, finalizer
from yt_playlist.library import spotify_transfer_policy as policy
from yt_playlist.repos.spotify_job_state import TOKEN


class TransferRejected(ValueError):
    def __init__(self, reason, detail):
        self.reason, self.detail = reason, detail
        super().__init__(detail)


class TransferReports:
    def __init__(self, settings, lock, *, now):
        self.settings, self.lock, self.now = settings, lock, now
        self.running = False
        self.message = None

    def load(self):
        try:
            value = self.settings.spotify_import_job()
        except (TypeError, ValueError):
            return None
        if not isinstance(value, dict):
            return None
        if value.get('source') and (
                (value['status'] == 'done' and policy.pending(value.get('report')))
                or (value['status'] == 'error' and (value.get('error') or '').startswith('TuneConsole stopped'))):
            value.update(status='queued', dismissed=False)
        return value

    def save(self, job):
        revision = self.settings.save_spotify_import_job(policy.retained_report(job))
        if revision is not None:
            job[TOKEN] = revision

    def current(self):
        """Read status without recovering or saving anything during navigation."""
        job = self.load()
        if not job or job.get('status') not in policy.ACTIVE_STATUSES:
            return job
        if not self.running and not job.get('source'):
            return policy.recovered(job, self.now())
        if not self.running:
            job['status'] = 'queued'
        return {**job, 'message': self.message or ('Queued' if job['status'] == 'queued' else 'Starting')}

    def delete(self):
        self.settings.delete_setting(policy.JOB_KEY)

    @finalizer
    def mark_missing_selection(self, revision):
        job = self.settings.spotify_import_header()
        if job and job.get(TOKEN) == revision and job['status'] in policy.ACTIVE_STATUSES:
            self.settings.save_spotify_import_header(policy.recovered(job, self.now()))


class SpotifyTransfer:
    def __init__(self, reports, selections, accounts, work, *, destination, parse, execute,
                 imported, reconcile_history, now, logger, report_schema):
        self.reports, self.selections, self.accounts, self.work = reports, selections, accounts, work
        self.destination, self.parse, self.execute = destination, parse, execute
        self.imported, self.reconcile_history = imported, reconcile_history
        self.now, self.logger, self.report_schema = now, logger, report_schema

    @contextmanager
    def operation(self):
        with self.reports.lock:
            if self.reports.running or (self.reports.current() or {}).get('status') in policy.ACTIVE_STATUSES:
                raise TransferRejected('busy', 'Wait for the current Spotify import to finish')
            yield

    def snapshot(self, token, *, consume=False):
        value = self.selections.get(token, self.now(), consume=consume)
        if value is None:
            raise TransferRejected('expired', 'Choose the export again to start an import.')
        return value

    def select(self, raw):
        return self.selection(self.parse(raw))

    def selection(self, parsed):
        token = self.selections.put({'parsed': parsed}, self.now())
        return {'parsed': parsed, 'identities': self.accounts(), 'selection_token': token}

    def _job(self, phase, identity, parsed):
        return {'status': 'running', 'phase': phase, 'started_at': self.now(),
                'account_id': identity.id, 'identity_label': identity.label,
                'report_schema': self.report_schema, **policy.source_counts(parsed)}

    def _launch(self, job, client, *, token=None):
        def run():
            try:
                return self._run_import(job, client)
            finally:
                with self.reports.lock:
                    self.reports.running = False
                    self.reports.message = None
        with self.reports.lock:
            if self.reports.running:
                raise TransferRejected('busy', 'Wait for the current Spotify import to finish')
            if token is not None:
                if (self.reports.current() or {}).get('status') in policy.ACTIVE_STATUSES:
                    raise TransferRejected('busy', 'Wait for the current Spotify import to finish')
                self.snapshot(token, consume=True)
            self.reports.running = True
        try:
            self.reports.save(job)
            try:
                self.work.start_worker(run, name='spotify-library-import', worker='spotify_transfer')
            except WorkClosing:
                raise
            except BaseException:
                try:
                    self.reports.save({**job, 'status': 'error', 'finished_at': self.now(),
                        'error': 'The import could not start. Open the same ZIP to try again.'})
                except Exception:
                    self.logger.warning('Could not record Spotify import startup failure', exc_info=True)
                raise
        except BaseException:
            with self.reports.lock:
                self.reports.running = False
            raise

    def _run_import(self, job, client):
        checkpoint = time.monotonic()

        def publish(message, progress, *, force=False):
            nonlocal checkpoint
            self.reports.message = message
            if force or time.monotonic() - checkpoint >= 20:
                job['report'] = progress.snapshot()
                self.reports.save(job)
                checkpoint = time.monotonic()

        progress = policy.ImportProgress(job['source'], job.get('report') or {}, publish,
                                         import_id=self.reports.settings.spotify_import_id(),
                                         reassess=job.pop('finished_at', None) is not None)
        try:
            report = self.execute(progress.selected, client, job['account_id'], self.now(), progress=progress)
            report = progress.finish(report)
            if policy.pending(report):
                check_stopping()
                self.reports.save({**job, 'status': 'queued', 'report': report})
                self.work.schedule('Spotify import recovery', self.resume, delay=60)
                return {'status': 'deferred'}
            if report['tracks_imported'] or report['albums_imported']:
                self.imported(self.now())
            self.reports.save({**job, 'status': 'done', 'finished_at': self.now(), 'report': report})
        except WorkClosing:
            self.reports.save({**job, 'status': 'queued', 'report': progress.snapshot()})
            raise
        except Exception:
            self.logger.exception('Spotify library import failed')
            self.reports.save({**job, 'status': 'error', 'finished_at': self.now(),
                'error': 'The import stopped. Open the same ZIP to resume recorded transfers.'})
            return {'status': 'failed'}
        try:
            self.reconcile_history()
        except WorkClosing:
            raise
        except Exception:
            self.logger.exception('Spotify history reconciliation deferred')
        return {'status': 'completed'}

    def resume(self):
        if self.reports.running:
            return
        job = self.reports.load()
        if not job or job.get('status') not in policy.ACTIVE_STATUSES:
            return
        if not job.get('source'):
            return self.reports.mark_missing_selection(job.get(TOKEN))
        try:
            identity, client = self.destination(job['account_id'])
            if identity.id != job['account_id']:
                return Again(60)
            job.pop('error', None)
            job.update(status='running', dismissed=False)
            self._launch(job, client)
        except TransferRejected as exc:
            if exc.reason != 'busy':
                return Again(60)

    def start(self, token, account_id, indices, include_albums):
        snapshot = self.snapshot(token)
        identity, client = self.destination(account_id)
        try:
            selected = policy.selection(snapshot['parsed'], indices, include_albums)
        except (ValueError, TypeError) as exc:
            raise TransferRejected('invalid', str(exc) or 'Invalid playlist selection') from exc
        job = {**self._job('import', identity, selected), 'source': selected}
        self._launch(job, client, token=token)
        return self.reports.current()

    def dismiss(self):
        with self.operation():
            job = self.reports.current()
            if not job or job.get('status') not in policy.ACTIVE_STATUSES:
                self.reports.save({**job, 'dismissed': True}) if job else self.reports.delete()

    def delete(self):
        with self.operation():
            self.reports.delete()
