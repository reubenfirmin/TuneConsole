"""Tracked local history processing, serialized with library history refreshes."""
import json
import hashlib
import asyncio
import logging

from yt_playlist.core.activity import WorkClosing

logger = logging.getLogger(__name__)
_ACTIVE_STATUSES = frozenset({'queued', 'running'})
_REPORT_SKIP_FIELDS = frozenset({'started_at', 'finished_at', 'seeded'})


def spotify_history_job_state(settings, *, active=False, progress=None, include_dismissed=False):
    """Return persisted Spotify history job state, reconciling stale active runs on read."""
    if active:
        return {
            'status': 'running' if progress else 'queued',
            'message': progress or 'Queued',
            'dismissed': False,
        }
    if callable(getattr(type(settings), 'get_document', None)):
        raw = settings.get_document('spotify_import_report')
    else:
        raw = settings.get_setting('spotify_import_report')
    if isinstance(raw, str):
        try:
            doc = json.loads(raw)
        except (TypeError, ValueError):
            return None
    elif isinstance(raw, dict):
        doc = raw
    else:
        return None
    if not isinstance(doc, dict) or 'status' not in doc:
        return None
    if doc.get('dismissed') and not include_dismissed:
        return None
    state = dict(doc)
    if state['status'] in _ACTIVE_STATUSES:
        return {
            **state,
            'status': 'error',
            'error': state.get('error') or 'TuneConsole stopped before the Spotify history import finished.',
        }
    if state['status'] == 'done' and 'report' not in state:
        state['report'] = {
            k: v for k, v in state.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and k not in _REPORT_SKIP_FIELDS
        }
    return state


class HistoryImports:
    def __init__(self, *, jobs, work, settings, history,
                 importers, seed_spotify, seed_takeout, resolve_spotify, now):
        self.jobs, self.work = jobs, work
        self.settings, self.history, self.importers = settings, history, importers
        self.seed_spotify, self.seed_takeout = seed_spotify, seed_takeout
        self.resolve_spotify, self.now = resolve_spotify, now

    def _save_spotify_state(self, state):
        if callable(getattr(type(self.settings), 'set_document', None)):
            self.settings.set_document('spotify_import_report', state)
        else:
            self.settings.set_setting('spotify_import_report', json.dumps(state))

    def _create_job(self, source):
        job = self.jobs.create(kind='history_import')
        job.parameters = {'source': source}
        if source != 'spotify':
            job.events.append({'text': 'Waiting for other history work…'})
        return job

    def _launch_job(self, job, source, raw):
        try:
            return self.work.start_worker(
                self._process, args=(job, source, raw),
                worker='history_import', outcome=lambda: job,
            )
        except WorkClosing:
            job.error = 'TuneConsole is closing. Try the import again after reopening.'
            job.outcome, job.done = 'failed', True
            raise
        except BaseException:
            job.error = 'History import failed to start. Try again.'
            job.outcome, job.done = 'failed', True
            raise

    def start(self, source, raw):
        if source == 'spotify':
            job, created = self.jobs.create_or_rejoin('history_import', {'source': source})
            if created:
                self._launch_job(job, source, raw)
            return self.current_state('spotify')
        job = self._create_job(source)
        self._launch_job(job, source, raw)
        return self.status(source)

    async def run(self, source, raw):
        job = self._create_job(source)
        future = self._launch_job(job, source, raw)
        return await asyncio.shield(asyncio.wrap_future(future))

    def _process(self, job, source, raw):
        progress = lambda text: job.events.append({'text': text})
        try:
            if source == 'spotify':
                self._save_spotify_state({'status': 'running', 'started_at': self.now(), 'dismissed': False})
            report = self.importers[source](raw, on_progress=progress)
            if 'error' in report:
                job.error = report['error']
                job.outcome = 'failed'
                if source == 'spotify':
                    self._save_spotify_state({
                        'status': 'error', 'error': report['error'],
                        'finished_at': self.now(), 'dismissed': False,
                    })
                job.result = {'report': report, 'seeded': 0}
                return job.result
            self.work.checkpoint()
            if report['matched']:
                self.settings.set_setting(source + '_imported_at', str(self.now()))
                if source == 'takeout':
                    progress('Checking imported history…')
                    self.history.repair_verified_imports()
            elif source == 'takeout':
                self.settings.set_setting('takeout_nag_dismissed_at', str(self.now()))
            self.work.checkpoint()
            progress('Adding unmatched artists to Discovery…')
            min_plays = max(3, round(report['span_days'] / 365))
            if source == 'spotify':
                # The importer captures identity before parsing. Presence
                # of that field is authoritative even if main changed.
                account_id = report.get('identity_id', report.get('account_id'))
                if 'identity_id' not in report and 'account_id' not in report:
                    account_id = self.resolve_spotify()
                seeded = self.seed_spotify(
                    account_id,
                    report['unmatched_artists'], self.now(), min_plays=min_plays,
                    import_key=hashlib.sha256(raw.encode() if isinstance(raw,str) else raw).hexdigest())
                # The display summary is aggregate. Minimal recording
                # descriptions for retries belong to the history controller.
                summary = {k: v for k, v in report.items()
                           if isinstance(v, (int, float)) and not isinstance(v, bool)}
                self._save_spotify_state({
                    **summary, 'status': 'done', 'seeded': seeded,
                    'finished_at': self.now(), 'dismissed': False,
                })
            else:
                seeded = self.seed_takeout(
                    report['unmatched_artists'], self.now(), min_plays=min_plays,
                    import_id=report['import_id'])
            if source == 'spotify':
                report = {k: v for k, v in report.items() if k != 'unmatched_artists'}
            job.result = {'report': report, 'seeded': seeded}
            job.outcome = 'complete'
            progress('Import complete.')
            return job.result
        except WorkClosing:
            job.error = 'TuneConsole is closing. Try the import again after reopening.'
            job.outcome = 'failed'
            if source == 'spotify':
                self._save_spotify_state({
                    'status': 'error', 'error': job.error, 'finished_at': self.now(), 'dismissed': False,
                })
            progress('Import interrupted.')
            raise
        except Exception:
            logger.warning('History import failed for source=%s', source, exc_info=True)
            job.error = 'History import failed.'
            job.outcome = 'failed'
            if source == 'spotify':
                self._save_spotify_state({
                    'status': 'error', 'error': job.error, 'finished_at': self.now(), 'dismissed': False,
                })
            progress('Import failed.')
            raise
        finally:
            job.done = True

    def status(self, source):
        job = self.jobs.latest('history_import', {'source': source})
        if job is None:
            return {'job_id': None, 'done': True, 'outcome': None, 'error': None, 'message': ''}
        return {'job_id': job.id, 'done': job.done, 'outcome': job.outcome, 'error': job.error,
                'message': job.events[-1]['text'] if job.events else ''}

    def current_state(self, source):
        if source != 'spotify':
            return None
        status = self.status('spotify')
        return spotify_history_job_state(
            self.settings, active=not status['done'], progress=status['message'], include_dismissed=True)

    def notice_state(self, source):
        if source != 'spotify':
            return None
        status = self.status('spotify')
        return spotify_history_job_state(
            self.settings, active=not status['done'], progress=status['message'], include_dismissed=False)

    def dismiss(self, source):
        if source != 'spotify':
            return
        state = spotify_history_job_state(
            self.settings, active=not self.status('spotify')['done'], include_dismissed=True)
        if state and state.get('status') not in _ACTIVE_STATUSES:
            self._save_spotify_state({**state, 'dismissed': True})
