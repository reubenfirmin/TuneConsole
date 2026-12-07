"""Tracked local history processing, serialized with library history refreshes."""
import json
import hashlib
import asyncio
import logging

from yt_playlist.core.activity import WorkClosing

logger = logging.getLogger(__name__)


class HistoryImports:
    def __init__(self, *, jobs, work, settings, history,
                 importers, seed_spotify, seed_takeout, resolve_spotify, now):
        self.jobs, self.work = jobs, work
        self.settings, self.history, self.importers = settings, history, importers
        self.seed_spotify, self.seed_takeout = seed_spotify, seed_takeout
        self.resolve_spotify, self.now = resolve_spotify, now

    async def run(self, source, raw):
        job = self.jobs.create(kind='history_import')
        job.parameters = {'source': source}
        job.events.append({'text': 'Waiting for other history work…'})
        try:
            future = self.work.start_worker(self._process, args=(job, source, raw),
                                            worker='history_import', outcome=lambda: job)
            return await asyncio.shield(asyncio.wrap_future(future))
        except WorkClosing:
            job.error = 'TuneConsole is closing. Try the import again after reopening.'
            job.outcome, job.done = 'failed', True
            raise

    def _process(self, job, source, raw):
        progress = lambda text: job.events.append({'text': text})
        try:
            report = self.importers[source](raw, on_progress=progress)
            if 'error' in report:
                job.error = report['error']
                job.outcome = 'failed'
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
                summary = {k: v for k, v in report.items() if isinstance(v, (int, float))}
                self.settings.set_setting('spotify_import_report', json.dumps(summary))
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
            progress('Import interrupted.')
            raise
        except Exception:
            logger.warning('History import failed for source=%s', source, exc_info=True)
            job.error = 'History import failed.'
            job.outcome = 'failed'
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
