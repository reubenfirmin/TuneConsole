"""Run the selected Spotify import and retain its actual results."""
from contextlib import contextmanager

from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.library import spotify_transfer_policy as policy
from yt_playlist.repos.spotify_job_state import TOKEN


class TransferRejected(ValueError):
    def __init__(self, reason, detail):
        self.reason, self.detail = reason, detail
        super().__init__(detail)


class TransferReports:
    def __init__(self, settings, lock, *, now, completed_report=None):
        self.settings, self.lock, self.now = settings, lock, now
        self.running = False
        self.completed_report = completed_report or (lambda job: job)

    def load(self):
        try:
            value = self.settings.spotify_import_job()
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def save(self, job):
        revision = self.settings.save_spotify_import_job(policy.retained_report(job))
        if revision is not None:
            job[TOKEN] = revision

    def current(self):
        """Read status without recovering or saving anything during navigation."""
        job = self.load()
        if not job or job.get('status') not in policy.ACTIVE_STATUSES:
            return self.completed_report(job) if job else None
        return job if self.running else policy.recovered(job, self.now())

    @finalizer
    def _recover_active(self):
        if self.running:
            return
        job = self.settings.spotify_import_header()
        if job and job['status'] in policy.ACTIVE_STATUSES:
            job = policy.recovered(job, self.now())
            self.settings.save_spotify_import_header(job)
        return job

    def recover(self):
        """Check on a reader first; mark an interrupted job on the writer that admits Start."""
        if self.running:
            return
        job = self.settings.spotify_import_header()
        if not job or job['status'] not in policy.ACTIVE_STATUSES:
            return job
        return self._recover_active()

    def delete(self):
        self.settings.delete_setting(policy.JOB_KEY)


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
            if self.reports.running:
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

    def _launch(self, job, target, name, *, token=None):
        def run():
            try:
                return target(job)
            finally:
                with self.reports.lock:
                    self.reports.running = False
        with self.operation():
            if token is not None:
                self.snapshot(token, consume=True)
            self.reports.save(job)
            # This is ownership of one import, not a lock held across provider
            # waits. Other urgent commands must be able to run at handoffs.
            self.reports.running = True
            try:
                self.work.start_worker(run, name=name, worker='spotify_transfer')
            except BaseException:
                self.reports.running = False
                try:
                    self.reports.save({**job, 'status': 'error', 'finished_at': self.now(),
                        'error': 'The import could not start. Open the same ZIP to try again.'})
                except Exception:
                    self.logger.warning('Could not record Spotify import startup failure', exc_info=True)
                raise

    def _run_import(self, selected, client, identity_id):
        def run(job):
            try:
                report = self.execute(selected, client, identity_id, self.now())
                if report['tracks_imported'] or report['albums_imported']:
                    self.imported(self.now())
                self.reports.save({**job, 'status': 'done', 'finished_at': self.now(), 'report': report})
                # History repair is independent of successful provider writes.
                # An error here must not discard the saved import outcome.
                try:
                    self.reconcile_history()
                except Exception:
                    self.logger.exception('Spotify history reconciliation deferred')
                return {'status': 'completed'}
            except Exception:
                self.logger.exception('Spotify library import failed')
                self.reports.save({**job, 'status': 'error', 'finished_at': self.now(),
                    'error': 'The import stopped. Open the same ZIP to resume recorded transfers.'})
                return {'status': 'failed'}
        return run

    def start(self, token, account_id, indices, include_albums):
        snapshot = self.snapshot(token)
        identity, client = self.destination(account_id)
        try:
            selected = policy.selection(snapshot['parsed'], indices, include_albums)
        except (ValueError, TypeError) as exc:
            raise TransferRejected('invalid', str(exc) or 'Invalid playlist selection') from exc
        job = {**self._job('import', identity, selected), 'source': selected}
        self._launch(job, self._run_import(selected, client, identity.id), 'spotify-library-import', token=token)
        return self.reports.current()

    def retry_unfinished(self):
        job = self.reports.current()
        if not job or job.get('status') != 'done' or not isinstance(job.get('source'), dict):
            raise TransferRejected('missing', 'Open the export again to retry unfinished items.')
        report = job.get('report') if isinstance(job.get('report'), dict) else {}
        details = report.get('details') if isinstance(report.get('details'), dict) else {}
        retry_playlists = {
            item['name']
            for item in details.get('playlists', ())
            if item.get('status') == 'failed' or item.get('tracks_unmatched')
        }
        retry_albums = {
            (item.get('title', ''), item.get('artist', ''))
            for item in details.get('albums', ())
            if item.get('status') == 'unmatched'
        }
        source = job['source']
        selected = {
            'playlists': [item for item in source.get('playlists', ()) if item.get('name') in retry_playlists],
            'albums': [item for item in source.get('albums', ())
                       if (item.get('title', ''), item.get('artist', '')) in retry_albums],
        }
        if not selected['playlists'] and not selected['albums']:
            raise TransferRejected('resolved', 'Nothing left to retry.')
        identity, client = self.destination(job.get('account_id'))
        retry_job = {**self._job('import', identity, selected), 'source': selected}
        self._launch(retry_job, self._run_import(selected, client, identity.id), 'spotify-library-retry')
        return self.reports.current()

    def dismiss(self):
        with self.operation():
            job = self.reports.current()
            if not job or job.get('status') not in policy.ACTIVE_STATUSES:
                self.reports.save({**job, 'dismissed': True}) if job else self.reports.delete()

    def delete(self):
        with self.operation():
            self.reports.delete()
