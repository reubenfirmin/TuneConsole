"""One queue-processing command, independent of thread and application context."""
from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing
from yt_playlist.providers.waterfall import REGISTRY

RADIO_RETRY_SECONDS = 3600


def positive_integer(value, default):
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


def resweep_days(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 30.0


class EnrichmentSelection:
    """Select useful provider work; the coordinator owns execution order."""
    def __init__(self, settings, queue, providers, now, *, limit=None):
        self.queue, self.providers, self.now = queue, providers, now
        self.limit = limit or positive_integer(settings.get_setting('enrich_batch_size', '40'), 40)
        self.stale_before = now() - resweep_days(settings.get_setting('enrich_resweep_days', '30')) * 86400

    def priority(self, keys):
        if not keys or self.providers == []:
            return []
        return self.queue.priority_enrich_batch(keys, min(self.limit, 24),
            max(self.stale_before, self.now() - RADIO_RETRY_SECONDS),
            providers=self.providers, now=self.now())

    def queued(self):
        if self.providers == []:
            return []
        return self.queue.next_enrich_batch(self.limit, providers=self.providers, now=self.now())

    def primary(self, keys):
        priority = self.priority(keys)
        if not priority:
            queued = self.queued()
            return queued, queued, 'queue'
        remaining = self.limit - len(priority)
        queued = []
        if remaining > 0:
            selected = {track['job_id'] for track in priority}
            queued = [track for track in self.queued() if track['job_id'] not in selected][:remaining]
        # Visible songs retain first place, while the rest of the normal batch
        # advances older work even when priority requests keep arriving.
        return priority + queued, queued, 'radio'

    def resweep(self):
        if self.providers == []:
            return []
        return self.queue.resweep_batch(self.limit, self.stale_before,
            providers=self.providers, now=self.now())


class EnrichmentDrain:
    def __init__(self, settings, queue, reports, state, *, now, configuration,
                 run_batch, retry_artwork, refresh, logger):
        self.settings, self.queue, self.reports, self.state = settings, queue, reports, state
        self.now, self.configuration, self.run_batch = now, configuration, run_batch
        self.retry_artwork, self.refresh, self.logger = retry_artwork, refresh, logger
        self.had_work = False
        self._next_expiry_check_at = 0.0
        self.last_available_providers = None

    def drain(self, *, limit=None, priority=(), registry=None, should_stop=lambda: False,
              activity=lambda **values: None):
        if should_stop():
            return 0, set()
        # Busy covers preparation and queue admission too. Clear the previous
        # lookup state before those phases so the banner does not claim a lookup.
        activity(state='waiting', text='Checking enrichment work.')
        now = self.now()
        if getattr(self.state, 'pending_expiry', False) or self.had_work or now >= self._next_expiry_check_at:
            self.state.expire_provider_alternatives(now)
            self._next_expiry_check_at = (
                0.0 if getattr(self.state, 'pending_expiry', False) else now + 3600.0
            )
        config = self.configuration(registry or REGISTRY)
        self.state.reconcile_provider_configuration(config)
        providers = [name for name, value in config.items() if value['status'] == 'available']
        self.last_available_providers = providers
        selection = EnrichmentSelection(self.settings, self.queue, providers, self.now, limit=limit)
        batch, coverage, scope = selection.primary(priority)
        artwork = 0
        if scope == 'queue':
            try:
                artwork = self.retry_artwork(should_stop=should_stop,
                    on_progress=lambda event: activity(warning=event['text']))
            except (WorkBudgetExceeded, WorkClosing):
                raise
            except Exception:
                self.logger.warning('artwork retry failed; continuing metadata enrichment', exc_info=True)
        if batch:
            self.had_work = True
        else:
            pending = None
            if self.had_work:
                pending = self.reports.has_pending_tracks()
                if not pending:
                    self.queue.save_caught_up_at(self.now())
                    self.had_work = False
            if providers:
                batch = selection.resweep()
            scope = 'refresh'
            if not batch:
                if pending is None:
                    pending = self.reports.has_pending_tracks()
                if providers and not pending:
                    self.queue.finish_run()
                activity(clear=not pending, state='waiting' if providers else 'blocked',
                    text=('Waiting for usable metadata or pending provider retries; other eligible work continues.'
                          if providers else 'No enrichment providers are available. Check Setup.'))
                return artwork, set()
        for track in coverage:
            if track.get('last_enriched_at') is not None:
                track['provider_jobs'] = self.state.enrichment_provider_jobs(track['recording_id'])
        completed = self.run_batch(batch, scope, should_stop, activity)
        keys = {track['identity_key'] for track in batch if track['job_id'] in completed}
        if completed:
            try:
                self.refresh(keys)
            except Exception:
                self.logger.warning('enrichment evidence notification failed', exc_info=True)
        return len(completed) + artwork, keys


class EnrichmentBatch:
    """Publish completed recordings as progress arrives, preserving partial batches."""
    def __init__(self, queue, config, waterfall, sink_for, *, now, stopped):
        self.queue, self.config, self.waterfall, self.sink_for = queue, config, waterfall, sink_for
        self.now, self.stopped = now, stopped

    def run(self, batch, scope, should_stop, activity):
        # The coordinator serializes domain work. Do not add a second admission
        # gate here: it would duplicate scheduling and silently skip useful work.
        completed, batch_keys = set(), {track['job_id'] for track in batch}

        def mark(keys):
            # A saved-evidence reconciliation is not another enrichment run.
            if scope != 'conflicts':
                self.queue.mark_recordings_enriched(keys, self.now())

        def progress(event):
            if event.get('warning'):
                activity(**({'state': 'waiting'} if event.get('retry_at') else {}), warning=event['text'])
                return
            key = event.get('job_id', event.get('track_id'))
            if event.get('type') == 'track' and event.get('fully_attempted') and key in batch_keys and key not in completed:
                mark([key])
                completed.add(key)
            activity(state=('blocked' if event.get('blocked') else
                            'waiting' if event.get('waiting') or event.get('deferred')
                            or event.get('type') == 'done'
                            or (event.get('type') == 'track' and not event.get('fully_attempted')) else
                            'retrying' if event.get('retrying') else 'running'),
                     text=event.get('text', ''))

        activity(state='running', scope=scope, text='Starting lookups…')
        try:
            attempted = self.waterfall(batch, self.config(), on_progress=progress,
                should_stop=should_stop, sink_for=self.sink_for, now_fn=self.now, reuse_completed=True,
                **({'include_artwork': False} if scope == 'conflicts' else {}))
            if not self.stopped():
                attempted = (set() if should_stop() else batch_keys) if attempted is None else set(attempted) & batch_keys
                mark(attempted - completed)
                completed.update(attempted)
            return completed
        except Exception:
            activity(state='error', text='A lookup failed. Retrying shortly; see Network for request details.')
            raise
