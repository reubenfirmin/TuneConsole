"""Bind application settings and host lifecycle capabilities to update commands."""
from yt_playlist.controllers.updates import UpdateCommands
from yt_playlist.composition import updatecheck
from yt_playlist.core.activity import activity_for
from yt_playlist.core.update_lifecycle import PendingRestart, acquire_restart_locks


def checks(store):
    return updatecheck.checks(store)


def desktop(ctx, stop_server):
    ctx.pending_restart = pending = PendingRestart(
        activity_for(ctx), ctx.updater, (ctx.spotify_import_lock,),
        ctx.jobs, ctx.logger, stop_server)
    return UpdateCommands(ctx.updater, pending)


def acquire_shutdown(ctx, **options):
    # Activity drains every admitted coordinator job, including sync. Only the
    # import's user-operation admission gate remains; it is not a writer mutex.
    return acquire_restart_locks(activity_for(ctx), (ctx.spotify_import_lock,),
                                 ctx.jobs, getattr(ctx, 'updater', None), **options)
