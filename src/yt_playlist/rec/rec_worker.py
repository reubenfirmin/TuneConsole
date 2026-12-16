"""Scheduled recommendation grooming on the application's single coordinator.

Groom at startup and on the configured clock. Plays, ratings, impressions,
imports, navigation and metadata updates accumulate evidence; none may wake a
recommendation pass. Fix incomplete grooming in subsequent scheduled passes,
never by restoring event triggers, debounce timers or request-time fitting.
"""
import logging
import threading
import time
from types import SimpleNamespace

from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.controllers.recommendation_jobs import (
    CollectionCommands, GroupCommands, MaintenanceCommands,
)
from yt_playlist.core.activity import (activity_for, cancellable_work, check_stopping, step_turn, WorkClosing,
                                       WorkBudgetExceeded)
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.core.numerics import limit_native_threads
from yt_playlist.core.worker_coordinator import Again, finalize
from yt_playlist.core.worker_phases import set_current_status, skip_current_record
from yt_playlist.rec.worker_queue import Job, PendingJobs
from yt_playlist.rec.worker_tasks import ServingTasks

GROOM_INTERVAL_S = 15 * 60
_GROUP_RANK_DEPS = frozenset({
    ('taste_groups', ''), ('group_members', ''), ('play_events', ''), ('playlist_items', ''),
    ('recordings', 'group:catalog'), ('recommendation_pools', ''),
    ('settings', 'key:rec_param:ppr_alpha'), ('settings', 'key:rec_param:ppr_iters'),
    ('settings', 'key:rec_param:ppr_tol'), ('settings', 'key:rec_param:ppr_rank_depth'),
})


def _readiness_deps():
    from yt_playlist.rec import mix_tuning
    return frozenset({
        ('recommendation_candidates', ''), ('recommendation_pools', ''),
        ('recordings', 'group:content_profile'), ('recordings', 'group:vibe_evidence'),
        ('recording_vibes', ''), *mix_tuning.PUBLICATION_INPUTS,
    })


def _rank_sweep_deps():
    from yt_playlist.rec import mix_tuning
    return frozenset({
        ('recordings', 'group:catalog'), ('recordings', 'group:content_profile'),
        ('recordings', 'group:vibe_evidence'), ('recording_vibes', ''),
        ('play_events', ''), ('playlist_items', ''), ('rec_feedback', ''), ('item_ratings', ''),
        ('taste_axes', ''), ('taste_groups', ''), ('group_members', ''), *mix_tuning.PUBLICATION_INPUTS,
    })


def _store_epoch(store):
    read_view = getattr(store, 'read_view', None)
    if callable(read_view):
        with read_view() as reader:
            db_epoch = getattr(reader, 'db_epoch', None)
            return db_epoch() if callable(db_epoch) else None
    db_epoch = getattr(store, 'db_epoch', None)
    return db_epoch() if callable(db_epoch) else None


class RecWorker:
    def __init__(self, ctx, discovery_tick_s=1800, gc_tick_s=86400, gc_initial_s=60,
                 *, enabled=True, groom_interval_s=GROOM_INTERVAL_S):
        from yt_playlist.rec import account_growth, home_vibe
        home_vibe.configure_access(lambda store, now: account_growth.vibes_allowed(store, now))
        self.ctx = ctx
        self.groom_interval_s = groom_interval_s
        self.discovery_tick_s = discovery_tick_s   # background discovery scan cadence (~30 min)
        self.gc_tick_s = gc_tick_s                 # generated-playlist GC cadence (daily)
        self.gc_initial_s = gc_initial_s           # first GC pass shortly after start (catches restarts)
        self._lock = threading.Lock()
        self.jobs = PendingJobs()
        self._running = False
        self._model_active = False
        self._discovering = False
        self._ticker_started = False
        self.enabled = enabled
        self._stop = threading.Event()
        self._scheduled = set()
        self._pending_steps = None
        self._catalog_groom_check = 0.
        self._first_ranking_pass = True
        self._rank_sweep_rev = None
        self._rank_sweep_at = 0.0
        self._group_rev = None
        self._readiness_rev = None
        self._rank_db_epoch = None
        self._rank_day = None
        from yt_playlist.rec.group_ranking import GroupPass
        from yt_playlist.composition.vibe_readiness_pass import ReadinessPass
        self._group_rankings = GroupPass()
        self._vibe_readiness = ReadinessPass()
        self.work = activity_for(ctx)
        limit_native_threads()
        from yt_playlist.rec.maintenance import Projections
        self.projections = Projections(ctx.store, ctx.now_fn, ctx.logger, accepting=self._accepting,
                                       schedule=self._schedule_projections, execute=self._stage,
                                       worker_run=self.work.worker_run)
        self.tasks = ServingTasks(ctx, self._stage, checkpoint=self.work.checkpoint)
        from yt_playlist.rec.progressive import Preparation
        self.preparation = Preparation(ctx.store)
        from yt_playlist.rec.retention_maintenance import Retention
        self.retention = Retention(ctx.store, ctx.now_fn, ctx.logger, execute=self._stage,
                                   monotonic=lambda: time.monotonic(), worker_run=self.work.worker_run)
        from yt_playlist.rec.model_calculations import FitCache
        self._fit_cache = FitCache()
        if self.enabled:
            with ctx.store._lock:
                pending = ctx.store.evidence_files.maintenance_state()['pending']
                ctx.store._evidence_recovery_pending = bool(pending)

    def start_ticker(self):
        """Register bounded maintenance turns with the application coordinator."""
        with self._lock:
            if self._ticker_started or not self.enabled:
                return
            self._stop.clear()
            self._ticker_started = True
        self._periodic('discovery', self._discovery_turn, self.discovery_tick_s, self.discovery_tick_s)
        self._periodic('catalog work', self._catalog_work_turn, 60, 2)
        self._periodic('history reconciliation', self._reconcile_history, 60, 2)
        self._periodic('recommendation grooming', self._groom, self.groom_interval_s, 3)
        self._periodic('recording rankings', self._rank_recordings, 60, 10)
        for name, target, interval, delay in (
                ('preparation expiry', self._release_idle_preparation, 30.0, 15.0),
                ('maintenance diagnostics', self.ctx.store.maintenance_diagnostics.flush, 15.0, 10.0),
                ('album feedback', self._poll_album_feedback, 15.0, 5.0),
                ('evidence storage', self._poll_evidence_storage, 30.0, 20.0),
                ('retention', self._poll_retention, 30.0, 25.0),
                ('catalog grooming', self._poll_catalog_groom, 15.0, 12.0),
                ('projections', self.projections.poll, 15.0, 8.0)):
            self._periodic(name, target, interval, delay)
        commands = CollectionCommands.for_context(self.ctx, self.work)
        self._periodic('generated collection', lambda: commands.generated(True),
                       self.gc_tick_s, self.gc_initial_s)
        self._periodic('generated retries', lambda: commands.generated(False),
                       min(60, self.gc_tick_s), self.gc_initial_s + min(60, self.gc_tick_s))

        def recovery():
            commands.recovery()
            return Again(min(60, self.gc_tick_s) if commands.recovery_pending() else self.gc_tick_s)

        def discoveries():
            try:
                commands.discoveries()
            except WorkBudgetExceeded:
                self.ctx.logger.info('GC: discovery pool deferred; retrying')
                return Again(min(60, self.gc_tick_s))

        self._periodic('collection recovery', recovery, self.gc_tick_s, self.gc_initial_s)
        self._periodic('discovery collection', discoveries, self.gc_tick_s, self.gc_initial_s)

    def _periodic(self, name, target, interval, delay):
        name = 'rec: ' + name
        self._scheduled.add(name)

        def turn():
            if self._stop.is_set() or not self.work.accepting:
                return
            try:
                with cancellable_work(self._stop.is_set):
                    return target()
            except WorkClosing:
                if not self._stop.is_set() and self.work.accepting:
                    raise

        self.work.schedule(name, turn, interval=interval, delay=delay)

    def _catalog_work_turn(self):
        from yt_playlist.rec import catalog_work_grooming
        if not self._accepting():
            return
        deferred = [None]

        def run():
            try:
                return catalog_work_grooming.run_one(
                    self.ctx.store, self.ctx.now_fn(), clients=self.ctx.client_provider,
                )
            except IntegrationUnavailable as error:
                deferred[0] = error
                return {'deferred': True}

        worked = self.work.run_worker('catalog_work_evidence', run, skip_empty=True)
        if (error := deferred[0]) is not None:
            retry_at = getattr(error, 'retry_at', None)
            delay = max(60.0, min(300.0, retry_at - self.ctx.now_fn())) if isinstance(retry_at, (int, float)) else 60.0
            return Again(delay)
        return Again(2 if worked else 60)

    def _capture_scoped_revisions(self, groups):
        store = self.ctx.store
        capture = getattr(store, 'capture_revisions', None)
        if callable(capture):
            union_deps = set().union(*groups.values())
            rev_id, gen, captured, external = finalize(capture, union_deps)
            return {
                name: (rev_id, gen, {k: v for k, v in captured.items() if k in deps}, external)
                for name, deps in groups.items()
            }
        epoch = _store_epoch(store)
        return dict.fromkeys(groups, epoch)

    def _rank_recordings(self):
        from yt_playlist.rec import recording_ranking
        if self._accepting():
            store = self.ctx.store
            now = self.ctx.now_fn()
            cur_day = int(now // 86400)
            cur_epoch = _store_epoch(store)
            sweep_fn = getattr(getattr(getattr(store, 'recommendations', None), 'repository', None),
                               'sweep_underway', None)
            if (not self._first_ranking_pass
                    and self._rank_sweep_rev is not None
                    and self._group_rev is not None
                    and self._readiness_rev is not None
                    and not self._group_rankings.remaining
                    and not self._vibe_readiness.pools
                    and cur_epoch is not None and cur_epoch == self._rank_db_epoch
                    and cur_day == self._rank_day
                    and not (callable(sweep_fn) and sweep_fn())):
                pending = store.prepared_content.has_pending()
                now_mono = time.monotonic()
                retry_at = self.jobs.retry[Job.PREPARE].retry_at
                if pending and now_mono >= retry_at:
                    self._schedule(full=False, prepare=True)
                    return Again(5)
                if pending and now_mono < retry_at:
                    return Again(max(5.0, min(60.0, retry_at - now_mono)))
                return Again(300)

            now_mono = time.monotonic()
            rank_deps = _rank_sweep_deps()
            readiness_deps = _readiness_deps()
            revs = self._capture_scoped_revisions({
                'rank': rank_deps,
                'group': _GROUP_RANK_DEPS,
                'readiness': readiness_deps,
            })
            cur_rank_rev = revs['rank']
            allow_new_sweep = (
                self._rank_sweep_rev != cur_rank_rev
                or (self._rank_day is not None and cur_day != self._rank_day)
            )
            sweep_active = bool(callable(sweep_fn) and sweep_fn())
            if allow_new_sweep or self._first_ranking_pass or sweep_active:
                busy = self.work.run_worker(Job.BUNDLES, recording_ranking.run_batch,
                                            store, now, skip_empty=True,
                                            catch_up=self._first_ranking_pass,
                                            allow_new_sweep=allow_new_sweep)
            else:
                busy = False
            ran = bool(busy)
            groups_more = False
            post_groups = {}
            if not busy:
                self._first_ranking_pass = False
                if ran or allow_new_sweep or self._rank_sweep_rev is None:
                    post_groups['rank'] = rank_deps
                else:
                    self._rank_sweep_rev = cur_rank_rev
                self._rank_sweep_at = now_mono
            else:
                self._rank_sweep_rev = None

            batch_checked = ran or allow_new_sweep or self._rank_sweep_rev is None
            post_batch_revs = (
                self._capture_scoped_revisions({'group': _GROUP_RANK_DEPS, 'readiness': readiness_deps})
                if batch_checked else revs
            )

            cur_group_rev = post_batch_revs['group']
            group_ran = False
            if self._group_rankings.remaining or self._group_rev is None or self._group_rev != cur_group_rev:
                ran = True
                group_ran = True
                groups_more = bool(self.work.run_worker(
                    Job.BUNDLES, self._group_rankings.run, store, self.ctx.now_fn(), skip_empty=True))
                if not self._group_rankings.remaining:
                    post_groups['group'] = _GROUP_RANK_DEPS

            cur_readiness_rev = post_batch_revs['readiness']
            readiness_ran = False
            if self._vibe_readiness.pools or self._readiness_rev is None or self._readiness_rev != cur_readiness_rev:
                ran = True
                readiness_ran = True
                self.work.run_worker(
                    Job.BUNDLES, self._vibe_readiness.run, store, self.ctx.now_fn(), skip_empty=True)
                if not self._vibe_readiness.pools:
                    post_groups['readiness'] = readiness_deps

            if post_groups:
                if ran or allow_new_sweep or self._rank_sweep_rev is None:
                    post_revs = self._capture_scoped_revisions(post_groups)
                else:
                    post_revs = {name: revs[name] for name in post_groups}
                if 'rank' in post_revs:
                    self._rank_sweep_rev = post_revs['rank']
                if 'group' in post_revs:
                    self._group_rev = post_revs['group']
                if 'readiness' in post_revs:
                    self._readiness_rev = post_revs['readiness']

            if (not busy and not groups_more and not self._group_rankings.remaining
                    and not self._vibe_readiness.pools):
                self._rank_db_epoch = _store_epoch(store)
                self._rank_day = cur_day

            pending = store.prepared_content.has_pending()
            now_mono = time.monotonic()
            retry_at = self.jobs.retry[Job.PREPARE].retry_at
            if pending and now_mono >= retry_at:
                self._schedule(full=False, prepare=True)
                return Again(5)
            if pending and now_mono < retry_at:
                return Again(max(5.0, min(60.0, retry_at - now_mono)))
            if busy or groups_more:
                return Again(2)
            return Again(60 if ran else 300)

    def _reconcile_history(self):
        if self._accepting():
            changed = self.ctx.store.history.reconcile_spotify(self.ctx.store.tracks.recording_matcher)
            return Again(60 if changed else 300)

    def _groom(self):
        """Read accumulated evidence on the clock, independently of request activity."""
        if not self._accepting():
            return
        from yt_playlist.rec import mix_tuning
        mix_tuning.expire(self.ctx.store, self.ctx.now_fn())
        commands = MaintenanceCommands(self.ctx.store, self.ctx.now_fn, self.preparation)
        now, retry = time.monotonic(), self.jobs.retry
        self._prepare_mix_listening()
        self._prepare_personal_scores()
        self._schedule(
            full=now >= retry[Job.FULL].retry_at and commands.full_due(retry[Job.FULL].dirty),
            prepare=now >= retry[Job.PREPARE].retry_at and self.preparation.due(self.ctx.now_fn()),
            groups=commands.groups_due(retry[Job.GROUPS].dirty, admitted=now >= retry[Job.GROUPS].retry_at),
            bundles=retry[Job.BUNDLES].dirty and now >= retry[Job.BUNDLES].retry_at,
            choices=now >= retry[Job.CHOICES].retry_at and commands.choices_due(),
            tv=now >= retry[Job.TV].retry_at and commands.tv_due(retry[Job.TV].dirty),
            stories=self.tasks.stories_due(), ratings=True, taste=True, home=True)

    def _release_idle_preparation(self):
        # Storage pauses stop admissions, so an idle snapshot cannot wait for
        # the next capture to release its WAL view and file-reader leases.
        # The coordinator serializes expiry with preparation turns.
        self.preparation.expire_capture(paused=not self._accepting())

    def _poll_album_feedback(self):
        from yt_playlist.rec import album_feedback
        if not self.enabled or self._stop.is_set() or not self.work.accepting:
            return 0

        def drain():
            # Keep admission ownership through SQL cancellation translation.
            with cancellable_work(self._stop.is_set):
                return album_feedback.try_drain(self.ctx.store, execute=self.work.run_worker)

        try:
            run = self.work.wrap('album feedback responses', drain)
        except WorkClosing:
            # Admission can close after the check above. This scheduled read
            # has not started; its durable intents remain for the next turn.
            return 0
        return run()

    def _prepare_mix_listening(self):
        from yt_playlist.library import mix_listening

        if not self._accepting():
            return

        def refresh():
            with cancellable_work(self._stop.is_set):
                return mix_listening.prepare(self.ctx.store, self.ctx.now_fn())

        return self.work.run_worker('mix_listening', refresh, skip_empty=True)

    def _prepare_personal_scores(self):
        from yt_playlist.library import personal_scores

        if not self._accepting():
            return

        def refresh():
            with cancellable_work(self._stop.is_set):
                return personal_scores.prepare(self.ctx.store, self.ctx.now_fn())

        return self.work.run_worker('personal_scores', refresh, skip_empty=True)

    def _poll_catalog_groom(self):
        next_check = getattr(self, '_catalog_groom_check', 0.0)
        if not self._accepting() or time.monotonic() < next_check:
            return
        with cancellable_work(self._stop.is_set):
            now = self.ctx.now_fn()
            if self.ctx.store.tracks.catalog_groom_due(now):
                self._catalog_groom_check = time.monotonic() + 5
                self.work.run_worker('catalog_groom', self.ctx.store.tracks.groom_catalog_batch, now)
            else:
                self._catalog_groom_check = time.monotonic() + 60

    def _poll_tv(self):
        state = self.jobs.retry[Job.TV]
        if self.jobs.has(Job.TV) or time.monotonic() < state.retry_at:
            return
        if MaintenanceCommands(self.ctx.store, self.ctx.now_fn, self.preparation).tv_due(state.dirty):
            self._schedule(full=False, tv=True)

    def _poll_evidence_storage(self):
        state = self.jobs.retry[Job.EVIDENCE_STORAGE]
        if not self.jobs.has(Job.EVIDENCE_STORAGE) and time.monotonic() >= state.retry_at:
            self._schedule(full=False, evidence_storage=True)

    def _poll_retention(self):
        state = self.jobs.retry[Job.RETENTION]
        if not self.jobs.has(Job.RETENTION) and time.monotonic() >= state.retry_at:
            self._schedule(full=False, retention=True)

    def shutdown(self):
        self._stop.set()
        for name in self._scheduled | {'recommendation updates'}:
            self.work.coordinator.cancel(name)
        self._scheduled.clear()
        with self._lock:
            self.jobs.cancel()

    def finish_shutdown(self):
        """Release paused work and its readers after the application has drained."""
        if self._pending_steps is not None:
            self._pending_steps.close()
            self._pending_steps = None
        self._model_active = self._running = False
        self.preparation.close()
        from yt_playlist.rec import group_roots
        group_roots.close_retention(self.ctx.store)
        self.ctx.store.retention.close()
        self._ticker_started = False
        self.ctx.store.maintenance_diagnostics.flush(force=True)

    def _discovery_turn(self):
        try:
            self.work.run_worker('discovery', self._discover, self.ctx.now_fn(), skip_empty=True)
        except WorkBudgetExceeded:
            delay = min(60, self.discovery_tick_s)
            self.ctx.logger.info('Discovery deferred by read deadline; retrying in %ss', delay)
            return Again(delay)

    def _discover(self, now):
        from yt_playlist.rec import discover
        if getattr(self.ctx.store, 'activity_paused', False):
            return None
        self._discovering = True
        try:
            limit_native_threads()
            with cancellable_work(self._stop.is_set):
                result = discover.run_discovery(self.ctx, now)
                # The next scheduled grooming pass incorporates discovery.
                check_stopping()
                return result
        finally:
            self._discovering = False

    @property
    def busy(self):
        """True while a rebuild is scheduled or running, driving the 'refreshing…' UI state."""
        with self._lock:
            return self._model_active or self.jobs.visible

    @property
    def preparing(self):
        """Keep the preparation notice visible between retries of runtime output."""
        if self.busy:
            return True
        with self._lock:
            return any(self.jobs.retry[job].dirty for job in
                (Job.PREPARE, Job.FULL, Job.BUNDLES, Job.HOME))

    @property
    def discovery_busy(self):
        """Include independent discovery ticks while keeping their last prepared picks visible."""
        return self.busy or self._discovering

    def trigger_cleanup_refresh(self):
        """Recalculate the cached cleanup card after a playlist changes."""
        self.projections.request('cleanup')

    def trigger_trends_refresh(self):
        """Queue the monthly recap through its coalescing summary owner."""
        self.projections.request('trends')

    def trigger_artist_images(self, artist_ids):
        """Coalesce on-screen artwork repairs separately from model and Home preparation."""
        if artist_ids:
            self._schedule(full=False, artist_images=artist_ids)

    def _accepting(self):
        return (self.enabled and not self._stop.is_set() and self.work.accepting
                and not getattr(self.ctx.store, 'activity_paused', False))

    def _schedule_projections(self, kinds):
        return self._schedule(full=False, **dict.fromkeys(kinds, True))

    def trigger_health_refresh(self):
        self.projections.request('model_health')

    def trigger_eclecticism_refresh(self):
        self.projections.request('eclecticism')

    @property
    def health_refresh_failed(self):
        return self.projections.failed('model_health')

    def trigger_tv_refresh(self):
        from yt_playlist.rec import tv
        tv.refresh(self.ctx.store)
        with self._lock:
            state = self.jobs.retry[Job.TV]
            state.dirty = True
        if time.monotonic() >= state.retry_at:
            return self._schedule(full=False, tv=True)
        return False

    def _schedule(self, *, full, ratings=False, trends=False, cleanup=False, bundles=False, home=False,
                  stories=False, artist_images=(), prepare=False, choices=False, analytics=False, groups=False, tv=False,
                  model_health=False, library_taste=False, eclecticism=False, evidence_storage=False, retention=False,
                  taste=False):
        with self._lock:
            recovery = ((evidence_storage or retention) and self.enabled and not self._stop.is_set()
                        and self.work.accepting
                        and not getattr(self.ctx.store, '_activity_paused', False))
            if not self._accepting() and not recovery:
                return False
            requested = {Job.FULL: full, Job.RATINGS: ratings, Job.PREPARE: prepare, Job.TRENDS: trends,
                         Job.CLEANUP: cleanup, Job.BUNDLES: bundles, Job.HOME: home, Job.STORIES: stories,
                         Job.ARTWORK: artist_images, Job.CHOICES: choices, Job.ANALYTICS: analytics,
                         Job.GROUPS: groups, Job.TV: tv, Job.MODEL_HEALTH: model_health, Job.LIBRARY_TASTE: library_taste,
                         Job.ECLECTICISM: eclecticism, Job.EVIDENCE_STORAGE: evidence_storage,
                         Job.RETENTION: retention, Job.TASTE: taste or ratings or home}
            for job, payload in requested.items():
                if payload:
                    self.jobs.merge(job, payload)
            if not any(requested.values()):
                return False
            if self._running:
                return True
            self._running = True
        self._start_loop()
        return True

    def _start_loop(self):
        try:
            self.work.schedule('recommendation updates', self._advance)
        except WorkClosing:
            self._running = False
            self._pending_steps = None
            self.shutdown()

    def _advance(self):
        try:
            limit_native_threads()
            if self._pending_steps is None:
                self._pending_steps = self._run_pending()
            more, result = step_turn(self._pending_steps)
            if more:
                return result
            self._pending_steps = None
        except WorkClosing:
            # Application admission may close before shutdown() is called.
            # Release arrivals and their pinned readers on either stop path.
            self.shutdown()
            self._pending_steps = None
            with self._lock:
                self._model_active = False
                self._running = False
            self.ctx.logger.info("rec worker stopped for shutdown")
        except Exception:
            # A failed error-report write must not leave a dead scheduler owning
            # arrivals forever. Keep queued intent for the next scheduled turn.
            self._pending_steps = None
            with self._lock:
                self._model_active = False
                self._running = False
            self.ctx.logger.warning('Recommendation worker stopped unexpectedly; '
                                    'pending work retained', exc_info=True)
        except BaseException:
            self._pending_steps = None
            with self._lock:
                self._model_active = False
                self._running = False
            raise

    def _run_pending(self):
        from yt_playlist.rec.worker_dispatch import PendingDispatch
        commands = SimpleNamespace(
            observations_pending=self.tasks.observations_pending,
            evidence=self.tasks.evidence,
            retention=self.retention.run,
            ratings=self.tasks.ratings,
            taste=self.tasks.taste,
            prepare=self._prepare_content,
            full_due=lambda: self.preparation.full_due(self.ctx.now_fn()),
            rebuild=self._rebuild,
            bundles=self._refresh_bundles,
            projection=self.projections.run,
            home=self.tasks.home,
            poll_tv=self._poll_tv,
            choices=self.tasks.choices,
            artwork=self.tasks.artwork,
            stories=self.tasks.stories,
            tv=self.tasks.tv,
            groups=self._prepare_groups,
        )
        dispatch = PendingDispatch(self.jobs.retry, commands, lock=self._lock,
            checkpoint=self.work.checkpoint, schedule=self._schedule,
            clock=time.monotonic, logger=self.ctx.logger, execute=self.work.run_worker)
        return self._run_batches(dispatch)

    def _run_batches(self, dispatch):
        while True:
            with self._lock:
                if self._stop.is_set() or not self.jobs:
                    # A later arrival starts its own loop. Do not reset its
                    # running flag when this generator finishes unwinding.
                    self._running = False
                    return
                self._model_active = self.jobs.visible
                batch = self.jobs.drain()
            try:
                yield from dispatch.steps(batch)
            finally:
                with self._lock:
                    self._model_active = False
            if Job.GROUPS in batch and not self._stop.is_set():
                dispatch.groups()
                yield

    def rebuild(self):
        """Run maintenance directly for background callers and command-line tools.

        An active worker absorbs direct calls into its current pass instead of
        fitting a second model concurrently. Interactive handlers never call this.
        Successful publication may enqueue Home and shadow-group continuations;
        Activity owns those until completion even when model-facing busy is false.
        Drain admitted work before releasing this worker's resources.
        """
        with self._lock:
            if self._stop.is_set() or not self.work.accepting:
                return
            if self._running:
                self.jobs.merge(Job.FULL)   # one's already in flight; absorb this request
                return
            self._running = True
            self._model_active = True
        try:
            self.work.worker(Job.FULL, self._rebuild)()
        finally:
            with self._lock:
                again = bool(self.jobs)
                self._running = again
                self._model_active = False
            if again:
                self._start_loop()

    def _stage(self, name, target, *args, **kwargs):
        limit_native_threads()
        with (cancellable_work(self._stop.is_set),
              work_span("rec: " + name, announce=True, level=logging.DEBUG)):
            return target(*args, **kwargs)

    def _prepare_content(self):
        """One bounded slice, then yield to ratings, summaries and foreground work."""
        state = self.jobs.retry[Job.PREPARE]
        if time.monotonic() < state.retry_at:
            return
        state.started(time.monotonic())
        now = self.ctx.now_fn()
        captured = self._stage('content input slice', self.preparation.capture, now)
        fitted = self._stage('content basis step', self.preparation.fit, now)
        state.succeeded()
        return captured or fitted

    def _prepare_groups(self):
        """Shadow work runs after serving jobs; background arrivals cannot starve it."""
        state = self.jobs.retry[Job.GROUPS]
        if time.monotonic() < state.retry_at:
            state.dirty = True
            return
        state.started(time.monotonic())

        outcome = GroupCommands(self.ctx.store, self.ctx.now_fn, self._stage,
                                self._stop.is_set, self.ctx.logger).prepare()
        # Current membership is projected when Home and On Air read their
        # shared ranks. Grooming a batch does not republish those ranks.
        if outcome.state == 'deferred':
            state.deferred(time.monotonic())
        elif outcome.state == 'failed':
            state.failed(time.monotonic())
        else:
            state.succeeded()
        return {'status': 'completed' if outcome.state == 'ready' else outcome.state}

    def _refresh_bundles(self):
        return self._prepare_bundles(None)

    def _prepare_bundles(self, execution=None):
        from yt_playlist.composition import pool_composition
        store = self.ctx.store
        # Model fitting can succeed while ranking fails. Keep the pool's retry
        # clock separate so it cannot stall ratings or reset its own backoff.
        with self._lock:
            state = self.jobs.retry[Job.BUNDLES]
            if time.monotonic() < state.retry_at:
                state.dirty = True
                skip_current_record()
                if execution is not None:
                    execution.record = False
                return None
        with self._lock:
            state.dirty = False
            state.started(time.monotonic())
        try:
            result = self._stage("recommendation maintenance", pool_composition.scheduled,
                                 store, self.ctx.now_fn(), checkpoint=self.work.checkpoint)
        except WorkClosing:
            raise
        except Exception:
            set_current_status('failed')
            if execution is not None:
                execution.status = 'failed'
            with self._lock:
                backoff = state.failed(time.monotonic())
            self.ctx.logger.warning('rec bundle preparation failed: attempt=%d retry_backoff=%.1fs; '
                                    'retaining published pools', state.failures, backoff, exc_info=True)
            return None
        if result is None:
            set_current_status('deferred')
            if execution is not None:
                execution.status = 'deferred'
            self.ctx.logger.debug("rec mode bundles deferred; retaining published pools")
            with self._lock:
                state.deferred(time.monotonic())
        else:
            with self._lock:
                state.succeeded()
            self.ctx.logger.debug("rec recording rankings updated")
            # Assemble the captured output through Home's existing worker.
            self._schedule(full=False, home=True)
            self._schedule(full=False, groups=True)
            self._poll_retention()
        return result

    def _rebuild(self):
        """Fit privately; keep the last completed model available throughout the work."""
        return self._fit_models(None)

    def _fit_models(self, execution=None):
        from yt_playlist.composition import model_composition
        from yt_playlist.rec import model_calculations, model_selection
        with self._lock:
            state = self.jobs.retry[Job.FULL]
            if time.monotonic() < state.retry_at:
                state.dirty = True
                skip_current_record()
                if execution is not None:
                    execution.record = False
                return
            state.started(time.monotonic())
        store, now_fn = self.ctx.store, self.ctx.now_fn
        restore = store.settings.get_setting('rec_selection_restore')
        restored = False
        if restore:
            self._stage('model followup', model_selection.update_followup, store, now_fn(), now_fn=now_fn)
            restored = store.model_selection.restore_model_selection(int(restore), now_fn())
            store.settings.delete_setting('rec_selection_restore')
        checkpoint = self.preparation.full_checkpoint(now_fn())
        rebuild_model = model_composition.preparation(store).rebuild

        def calculate():
            try:
                return rebuild_model(now_fn(), keep_collaborative=restored,
                    memory_bytes=self.preparation.budget.full_memory_bytes, fit_cache=self._fit_cache)
            except model_calculations.MemoryBudgetExceeded:
                store.maintenance_diagnostics.record('deferred', reasons=('full-fit-memory-budget',))
            except WorkBudgetExceeded:
                store.maintenance_diagnostics.record('deferred', reasons=('full-fit-time-budget',))

        built = self._stage('recommendation models', calculate)
        if built is None:
            set_current_status('deferred')
            if execution is not None:
                execution.status = 'deferred'
            self.ctx.logger.debug('rec models deferred: inputs changed during fitting; retaining published model')
            with self._lock:
                state.deferred(time.monotonic())
            # Candidate caches can use the last coherent model while metadata is
            # still arriving. Their independent retry clock bounds ranking work.
            self.work.run_worker(Job.BUNDLES, self._refresh_bundles)
            return
        with self._lock:
            state.succeeded()
        self.preparation.completed_full(checkpoint)
        try:
            self._stage('model selection', model_selection.maintain, store, now_fn(), now_fn=now_fn)
        except WorkClosing:
            raise
        except Exception:
            self.ctx.logger.warning('automatic model comparison failed; retaining published models', exc_info=True)
        self.work.run_worker(Job.BUNDLES, self._refresh_bundles)
