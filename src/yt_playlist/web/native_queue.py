"""Wire the shared YouTube player to the app and its recording queue."""
from yt_playlist.core.music_api_contract import PlayMusic
from yt_playlist.composition.music_api_composition import music_api
from yt_playlist.controllers.youtube.playback import native_queue_request, YouTubePlayback


def playback_for(ctx):
    if getattr(ctx, 'youtube_playback', None) is None:
        ctx.youtube_playback = YouTubePlayback(ctx.bridge, youtube=ctx.store.youtube,
            clients=lambda: ctx.client_provider() if hasattr(ctx, 'client_provider') else ctx.clients(),
            request=lambda pid, **options: queue_request(ctx, pid, **options), work=ctx.work)
    return ctx.youtube_playback


def queue_request(ctx, playlist_id, **options):
    return native_queue_request(ctx.store.youtube, ctx.store.accounts,
        lambda pid: music_api(ctx).queue(PlayMusic(kind="playlist", id=pid)), playlist_id, **options)
