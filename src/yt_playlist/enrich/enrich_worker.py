"""Bounded enrichment turns on the application's WorkerCoordinator."""
import threading

from yt_playlist.providers import enrichment
from yt_playlist.providers.enrichment_attempts import TrackSink
from yt_playlist.providers.waterfall import run_waterfall, REGISTRY
from yt_playlist.core.activity import activity_for, cancellable_work, WorkClosing
from yt_playlist.controllers.enrichment_drain import EnrichmentDrain, EnrichmentBatch
from yt_playlist.controllers.enrichment_conflicts import EnrichmentConflicts
from yt_playlist.core.worker_coordinator import Again, finalize


class EnrichWorker:
    def __init__(self, ctx, idle_sleep_s=3.0, waterfall_fn=run_waterfall):
        self.ctx = ctx
        self.idle_sleep_s = idle_sleep_s
        self.waterfall_fn = waterfall_fn
        self._lock = threading.Lock()
        self._started = False
        self._busy = False
        self._shutdown = False
        self._activity = {}
        self._priority = {}
        self._priority_revision = 0
        self._idle_streak = 0
        self.work = activity_for(ctx)
        from yt_playlist.enrich import artwork
        self.commands = EnrichmentDrain(ctx.store.settings, ctx.store.enrichment_queue,
            ctx.store.enrichment_reports, ctx.store.enrichment_state, now=self._now,
            configuration=lambda registry: enrichment.provider_configuration(ctx.store, registry),
            run_batch=self._run_batch,
            retry_artwork=lambda **kwargs: artwork.retry_due(ctx.store, self._now, **kwargs),
            refresh=self._refresh, logger=ctx.logger)
        self.conflicts = EnrichmentConflicts(ctx.store.enrichment, ctx.store.enrichment_state,
            ctx.store.tracks, now=self._now, run_batch=self._run_batch, refresh=self._refresh)

    def _now(self):
        return self.ctx.now_fn()

    # --- settings (re-read each cycle so changes take effect on the next batch) ------------------
    def _enabled(self) -> bool:
        return self.ctx.store.settings.get_setting("enrich_worker_enabled", "1") == "1"

    def _stop(self) -> bool:
        """should_stop for run_waterfall: abort the in-flight batch on pause or shutdown."""
        return (self._shutdown or not self._enabled()
                or getattr(self.ctx.store, 'activity_paused', False))

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def activity(self) -> dict:
        """A thread-safe snapshot for the live status panel; never persisted as a setting."""
        with self._lock:
            return dict(self._activity)

    # --- lifecycle ------------------------------------------------------------------------------
    def start_ticker(self):
        """Register enrichment (idempotent). Seeds enrich_caught_up_at on first run so the existing
        corpus counts as 'not new' (ordered by plays), only future arrivals jump the queue."""
        with self._lock:
            if self._started:
                return
            self._started = True
            self._shutdown = False
            self._idle_streak = 0
        self.ctx.store.enrichment_queue.save_caught_up_at(self._now(), initialize=True)
        self.work.schedule('enrichment', self._turn, interval=self.idle_sleep_s)

    def trigger(self):
        """Make the next turn due now, coalescing repeated arrivals."""
        if self._started and not self._shutdown:
            self._idle_streak = 0
            self.work.schedule('enrichment', self._turn, interval=self.idle_sleep_s)

    def prioritize(self, keys):
        """Put the current radio view first; yield bulk work at the next track boundary."""
        with self._lock:
            priority = list(dict.fromkeys([*keys, *self._priority]))[:96]
            if priority != list(self._priority):
                self._priority = dict.fromkeys(priority)
                self._priority_revision += 1
        self.trigger()

    def _batch_stopped(self, revision):
        if self._stop():
            return True
        with self._lock:
            return revision != self._priority_revision

    def shutdown(self):
        self._shutdown = True
        self._started = False
        self.work.coordinator.cancel('enrichment')

    def _turn(self):
        if self._shutdown or not self._enabled():
            return
        try:
            with cancellable_work(lambda: self._shutdown):
                count = self.drain_once(limit=1)
        except WorkClosing:
            return
        if count:
            self._idle_streak = 0
            return Again(0)
        self._idle_streak += 1
        delay = min(60.0, self.idle_sleep_s * (2 ** min(self._idle_streak - 1, 5)))
        return Again(delay)

    # --- the drain step (synchronous; the unit tests call this directly) -------------------------
    def drain_once(self, limit=None) -> int:
        """Process one batch from the shared queue, then re-sweep stale tracks once it is empty.
        Completed tracks remain stamped even if a later lookup is interrupted."""
        return self.work.run_worker('enrichment', self._drain_once, limit, skip_empty=True)

    def _drain_once(self, limit):
        with self._lock:
            priority = list(self._priority)
            priority_revision = self._priority_revision
        self._busy = True
        try:
            registry = getattr(self.waterfall_fn, 'keywords', {}).get('registry', REGISTRY)
            count, completed = self.commands.drain(limit=limit, priority=priority,
                registry=registry,
                should_stop=lambda: self._batch_stopped(priority_revision), activity=self._update_activity)
            with self._lock:
                for key in completed:
                    self._priority.pop(key, None)
            providers = self.commands.last_available_providers
            if providers is None:
                providers = [row['name'] for row in enrichment.load_config(self.ctx.store)
                             if row.get('enabled') and row['name'] in registry
                             and registry[row['name']].available(self.ctx.store)]
            return count + self.conflicts.drain(providers,
                lambda: self._batch_stopped(priority_revision), self._update_activity)
        finally:
            self._busy = False

    def _update_activity(self, clear=False, **values):
        with self._lock:
            if clear:
                self._activity = {}
            else:
                self._activity.update(values, updated_at=self._now())

    def _refresh(self, keys):
        if keys:
            finalize(self.ctx.store.rec_refresh.enqueue)
            if (radio := getattr(self.ctx, 'radio', None)) is not None and hasattr(radio, 'notify_metadata'):
                radio.notify_metadata(keys)

    def _run_batch(self, batch, scope, should_stop, activity):
        def lookup(*args, **kwargs):
            if scope != 'conflicts':
                self.ctx.store.enrichment_queue.start_run()
            return self.waterfall_fn(self.ctx.store, *args, **kwargs)

        commands = EnrichmentBatch(self.ctx.store.enrichment_queue,
            lambda: enrichment.load_config(self.ctx.store),
            lookup,
            lambda track: TrackSink(self.ctx.store, track), now=self._now, stopped=self._stop)
        return commands.run(batch, scope, should_stop, activity)
