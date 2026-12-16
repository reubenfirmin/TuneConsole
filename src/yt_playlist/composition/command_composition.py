"""Compose CustomCommands with its repository and command-log dependencies."""
from yt_playlist.controllers.custom_commands import CustomCommands
from yt_playlist.core.command_log import CommandLog
from yt_playlist.core.paths import logs_dir
from yt_playlist.composition.music_api_composition import music_api
from yt_playlist.repos.commands import CommandsRepo


def start_custom_commands(ctx):
    store = ctx.store
    repo = CommandsRepo(store)
    commands = CustomCommands(
        repo,
        CommandLog(logs_dir() / 'command-executions.jsonl'),
        lambda recording: music_api(ctx).metadata(recording),
        repo.resolve,
        already_liked=repo.already_liked,
        playlist=repo.playlist,
        work=ctx.work,
        now=ctx.now_fn,
    )
    store.command_hooks.connect_commands(commands)
    return commands


def stop_custom_commands(ctx):
    commands = ctx.custom_commands
    ctx.store.command_hooks.disconnect_commands(commands)
    commands.shutdown()
