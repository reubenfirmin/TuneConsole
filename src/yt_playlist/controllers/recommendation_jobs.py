"""Feature commands invoked by the serialized recommendation scheduler."""
from dataclasses import dataclass

from yt_playlist.core.activity import WorkClosing, WorkBudgetExceeded, cancellable_work


@dataclass(frozen=True)
class GroupOutcome:
    state: str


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

    def choices_due(self):
        """Check retained choices on every scheduled pass, without gating publication."""
        from yt_playlist.rec import choice_evidence, daily_model_selection
        from yt_playlist.rec import recurring_choices
        now = self.now()
        fit = recurring_choices.publication(self.store)
        return (fit is None or now >= fit['document']['expires_at']
                or fit['document']['watermark'] != self.store.rec_ledger.evidence().generation()
                or recurring_choices.listening_changed(self.store, fit['document'], now)
                or choice_evidence.daily_due(self.store, now) or daily_model_selection.due(self.store, now))

    def tv_due(self, dirty):
        from yt_playlist.rec import tv
        return dirty or tv.due(self.store, self.now())


class CollectionCommands:
    @classmethod
    def for_context(cls, ctx, work):
        from yt_playlist.core.bridge import playback_playlists
        from yt_playlist.rec import discover

        def protected_playlists():
            bridge = getattr(ctx, 'bridge', None)
            radio = getattr(ctx, 'radio', None)
            protected = playback_playlists(bridge)
            player = getattr(ctx, 'music_player', None)
            if player is not None:
                protected.update(player.protected_playlists())
            protected.update(ctx.store.radio_checkpoints.protected_app_mirrors())
            if radio is not None and (playlist := radio.collection_protected_playlist()):
                protected.add(playlist)
            return protected

        return cls(ctx.store, ctx.client_provider, ctx.now_fn, work.worker, ctx.logger,
                   lambda now: discover.gc_discovery(ctx, now), protected_playlists=protected_playlists)

    def __init__(self, store, clients, now, execute, logger, discovery, *, protected_playlists=tuple):
        self.store, self.clients, self.now, self.execute = store, clients, now, execute
        self.logger, self.discovery = logger, discovery
        self.protected_playlists = protected_playlists

    def next_retry(self):
        from yt_playlist.library import playlist_gc_retry
        return playlist_gc_retry.next_retry_at(self.store)

    def generated(self, full):
        from yt_playlist.library import generated_acquisition as playlist_generated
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
