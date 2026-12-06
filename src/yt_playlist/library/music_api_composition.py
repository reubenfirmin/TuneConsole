"""Shared recording metadata for HTTP, MCP and the compact command projection."""
from yt_playlist.controllers.music_api import MusicAPI
from yt_playlist.repos.music_api import MusicAPIRepo


def music_api(ctx):
    return MusicAPI(MusicAPIRepo(ctx.store), profiles=ctx.store.musical_profiles,
        tracks=ctx.store.tracks, playlists=ctx.store.playlists, music=ctx.local_music,
        prepare_album=ctx.album_commands().prepare)
