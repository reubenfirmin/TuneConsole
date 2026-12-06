"""Feature commands invoked by the serialized recommendation scheduler."""
from dataclasses import dataclass

from yt_playlist.core.activity import WorkClosing, WorkBudgetExceeded, cancellable_work


class PendingCommands:
    def __init__(self, store, now, stage, tasks, *, retention, prepare, full_due,
                 rebuild, bundles, projection, poll_tv, groups, execute=None):
        self.store, self.now, self.stage, self.tasks = store, now, stage, tasks
        self.retention, self.prepare, self.full_due = retention, prepare, full_due
        self.rebuild, self.bundles = rebuild, bundles
        self.projection, self.poll_tv, self.groups = projection, poll_tv, groups
        self.execute = execute

    def retirement_pending(self):
        return getattr(self.store, '_recommendation_retirement_pending', False)

    def observations_pending(self):
        return self.store.choice_capture.has_choice_captures()

    def cleanup(self, batch):
        from yt_playlist.rec import candidate_refresh, recommendation_retirement
        from yt_playlist.rec.worker_queue import Job
        pending = self.retirement_pending()
        if Job.RETENTION in batch:
            pending |= self.store.recommendations.retirement_pending()
        if pending or (any(job in batch for job in (Job.FULL, Job.BUNDLES))
                       and candidate_refresh.check_due(self.store, self.now())):
            self.stage('recommendation cleanup', recommendation_retirement.drain, self.store, self.now())

    def cleanup_failed(self):
        self.store._recommendation_retirement_pending = True

    def evidence(self, *, should_yield):
        from yt_playlist.rec import choice_evidence
        return self.stage('listening evidence storage', choice_evidence.maintain_storage,
                          self.store, self.now(), should_yield=should_yield)

    def ratings(self):
        return self.tasks.ratings()

    def taste(self):
        return self.tasks.taste()

    def home(self):
        return self.tasks.home()

    def choices(self):
        before = self.store.settings.get_setting('rec_selection_active_run')
        result = self.tasks.choices()
        after = self.store.settings.get_setting('rec_selection_active_run')
        return before != after or bool(result and result.get('published_vectors'))

    def artwork(self, payload):
        return self.tasks.artwork(payload)

    def stories(self):
        return self.tasks.stories()

    def tv(self):
        from yt_playlist.rec import tv
        more = self.tasks.tv()
        return more, bool(more and len(tv.queue(self.store, self.now())) < tv.QUEUE_SIZE)


class ModelCommands:
    def __init__(self, store, now, stage, preparation, fit_cache, stopping, logger):
        self.store, self.now, self.stage = store, now, stage
        self.preparation, self.fit_cache, self.stopping = preparation, fit_cache, stopping
        self.logger = logger

    def fit(self):
        from yt_playlist.rec import model_refresh, model_selection
        restore = self.store.settings.get_setting('rec_selection_restore')
        restored = False
        if restore:
            self.stage('model followup', model_selection.update_followup, self.store,
                       self.now(), now_fn=self.now)
            restored = self.store.model_selection.restore_model_selection(int(restore), self.now())
            self.store.settings.delete_setting('rec_selection_restore')
        checkpoint = self.preparation.full_checkpoint(self.now())

        def calculate():
            try:
                with cancellable_work(self.stopping):
                    return model_refresh.rebuild(self.store, self.now(), keep_collaborative=restored,
                        memory_bytes=self.preparation.budget.full_memory_bytes, fit_cache=self.fit_cache)
            except model_refresh.MemoryBudgetExceeded:
                self.store.maintenance_diagnostics.record('deferred', reasons=('full-fit-memory-budget',))
            except WorkBudgetExceeded:
                self.store.maintenance_diagnostics.record('deferred', reasons=('full-fit-time-budget',))

        result = self.stage('recommendation models', calculate)
        if result is None:
            return None
        return result, checkpoint

    def complete(self, checkpoint):
        from yt_playlist.rec import model_selection
        self.preparation.completed_full(checkpoint)
        try:
            self.stage('model selection', model_selection.maintain, self.store, self.now(), now_fn=self.now)
        except WorkClosing:
            raise
        except Exception:
            self.logger.warning('automatic model comparison failed; retaining published models', exc_info=True)


@dataclass(frozen=True)
class GroupOutcome:
    state: str
    refresh_home: bool = False


class GroupCommands:
    def __init__(self, store, now, stage, stopping, logger):
        self.store, self.now, self.stage = store, now, stage
        self.stopping, self.logger = stopping, logger

    def prepare(self):
        from yt_playlist.rec import group_graph, group_viz, live_group_worker
        try:
            with cancellable_work(self.stopping):
                if not group_viz.prepared(self.store):
                    self.stage('seed current likeness groups', live_group_worker.seed,
                               self.store, self.now())
                if not group_viz.prepared(self.store):
                    return GroupOutcome('deferred')
                if group_graph.initial_due(self.store):
                    self.stage('initial musical graph sweep', group_graph.prepare_initial,
                               self.store, self.now())
                elif group_graph.groom_due(self.store, self.now()):
                    self.stage('groom current likeness groups', live_group_worker.groom_batch,
                               self.store, self.now())
            return GroupOutcome('ready')
        except (WorkClosing, WorkBudgetExceeded):
            raise
        except Exception:
            self.logger.warning('Current likeness grooming deferred', exc_info=True)
            return GroupOutcome('failed')


class MaintenanceCommands:
    def __init__(self, store, now, preparation):
        self.store, self.now, self.preparation = store, now, preparation

    def groups_due(self, dirty, *, admitted=True):
        from yt_playlist.rec import group_graph, group_viz
        if not admitted:
            return False
        return (dirty or not group_viz.prepared(self.store) or group_graph.initial_due(self.store)
                or group_graph.groom_due(self.store, self.now()))

    def full_due(self, dirty=False):
        return ((dirty or self.store.rec_refresh.has_pending_changes())
                and self.preparation.full_due(self.now()))

    def bundles_due(self):
        from yt_playlist.rec import candidate_refresh
        now = self.now()
        if candidate_refresh.check_due(self.store, now):
            if (not self.store.recommendations.head('home')
                    or candidate_refresh.due(self.store, now)):
                return True
            candidate_refresh.checked(self.store, now)
        return False

    def choices_due(self):
        """Check retained choices on every scheduled pass, without gating publication."""
        from yt_playlist.library import recurring_choice_composition
        from yt_playlist.rec import choice_evidence, daily_model_selection
        from yt_playlist.rec import recurring_choices
        now = self.now()
        fit = recurring_choices.publication(self.store)
        return (fit is None or now >= fit['document']['expires_at']
                or fit['document']['watermark'] != self.store.rec_ledger.evidence().generation()
                or recurring_choice_composition.listening_changed(self.store, fit['document'], now)
                or choice_evidence.daily_due(self.store, now) or daily_model_selection.due(self.store, now))

    def tv_due(self, dirty):
        from yt_playlist.rec import tv
        return dirty or tv.due(self.store, self.now())


class CollectionCommands:
    def __init__(self, store, clients, now, execute, logger, discovery, *, protected_playlists=tuple):
        self.store, self.clients, self.now, self.execute = store, clients, now, execute
        self.logger, self.discovery = logger, discovery
        self.protected_playlists = protected_playlists

    def next_retry(self):
        from yt_playlist.library import playlist_gc_retry
        return playlist_gc_retry.next_retry_at(self.store)

    def generated(self, full):
        from yt_playlist.library import playlist_generated
        retry = self.next_retry()
        due = full or retry is not None and retry <= self.now()
        clients = (self.clients() or {}) if due else {}
        if due:
            options = {} if full else {'retry_only': True}
            collected = self.execute('generated_cleanup',
                playlist_generated.gc_generated_playlists, self.store, clients, self.now(), now_fn=self.now,
                protected_playlists=self.protected_playlists, **options)()
            if collected:
                self.logger.info('GC: collected %d unplayed generated playlist(s): %s',
                                 len(collected), ', '.join(item['title'] for item in collected))

    def recovery(self):
        self.execute('collection_recovery', self.store.retention.maintain_collection_recovery)()

    def recovery_pending(self):
        return self.store.retention.collection_recovery_pending()

    def discoveries(self):
        result = self.execute('discovery_cleanup', self.discovery, self.now())()
        if any(result.values()):
            self.logger.info('GC: discovery pool removed %s', result)
