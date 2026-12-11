"""Compose CustomCommands with its repository and command-log dependencies."""
from yt_playlist.controllers.custom_commands import CustomCommands
from yt_playlist.core.command_log import CommandLog
from yt_playlist.core.paths import logs_dir
from yt_playlist.composition.music_api_composition import music_api
from yt_playlist.repos.commands import CommandsRepo


def custom_commands(ctx):
    store = ctx.store
    repo = CommandsRepo(store)
    return CustomCommands(
        store.settings,
        CommandLog(logs_dir() / 'command-executions.jsonl'),
        lambda recording: music_api(ctx).metadata(recording),
        repo.resolve,
        already_liked=repo.already_liked,
        playlist=repo.playlist,
        work=ctx.work,
        now=ctx.now_fn,
    )
