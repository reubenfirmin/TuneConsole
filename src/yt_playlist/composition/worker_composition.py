"""Bind feature commands to the one existing recommendation worker."""
from yt_playlist.controllers.recommendation_jobs import (CollectionCommands, GroupCommands,
    MaintenanceCommands, ModelCommands, PendingCommands)


def pending_commands(worker):
    return PendingCommands(worker.ctx.store, worker.ctx.now_fn, worker._stage, worker.tasks,
        retention=worker.retention.run, prepare=worker._prepare_content,
        full_due=lambda: worker.preparation.full_due(worker.ctx.now_fn()),
        rebuild=worker._do_rebuild, bundles=worker._refresh_bundles,
        projection=lambda name: worker._refresh_trends() if name == 'trends' else worker.projections.run(name),
        poll_tv=worker._poll_tv, groups=worker._prepare_groups, execute=worker.work.run_worker)


def model_commands(worker):
    from yt_playlist.composition import model_composition
    return ModelCommands(worker.ctx.store, worker.ctx.now_fn, worker._stage, worker.preparation,
                         worker._fit_cache, worker._stop.is_set, worker.ctx.logger,
                         rebuild=model_composition.preparation(worker.ctx.store).rebuild)


def group_commands(worker):
    return GroupCommands(worker.ctx.store, worker.ctx.now_fn, worker._stage,
                         worker._stop.is_set, worker.ctx.logger)


def maintenance_commands(worker):
    return MaintenanceCommands(worker.ctx.store, worker.ctx.now_fn, worker.preparation)


def collection_commands(worker):
    from yt_playlist.core.bridge import playback_playlists
    from yt_playlist.rec import discover

    def protected_playlists():
        bridge = getattr(worker.ctx, 'bridge', None)
        radio = getattr(worker.ctx, 'radio', None)
        protected = playback_playlists(bridge)
        player = getattr(worker.ctx, 'music_player', None)
        if player is not None:
            protected.update(player.protected_playlists())
        protected.update(worker.ctx.store.radio_checkpoints.protected_app_mirrors())
        if radio is not None and (playlist := radio.collection_protected_playlist()):
            protected.add(playlist)
        return protected

    return CollectionCommands(worker.ctx.store, worker.ctx.client_provider, worker.ctx.now_fn,
        worker.work.worker, worker.ctx.logger, lambda now: discover.gc_discovery(worker.ctx, now),
        protected_playlists=protected_playlists)
