"""Shared recording metadata for HTTP, MCP and the compact command projection."""
from yt_playlist.controllers.music_api import MusicAPI
from yt_playlist.repos.music_api import MusicAPIRepo


def music_api(ctx, *, store=None):
    target = ctx.store if store is None else store
    return MusicAPI(MusicAPIRepo(target), profiles=target.musical_profiles,
        tracks=target.tracks, playlists=target.playlists, music=ctx.local_music, predictions=target.vibe_predictions,
        prepare_album=lambda browse: ctx.album_commands().prepare(browse))
