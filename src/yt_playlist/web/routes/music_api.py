"""Local music API used by the stdio MCP companion and command integrations."""
import asyncio
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from starlette.concurrency import run_in_threadpool
from urllib.parse import urlsplit
from uuid import uuid4

from yt_playlist.core.music_api_contract import AppendMusicPlaylist, CreateMusicPlaylist, PlayMusic, SearchMusic, StartRadio
from yt_playlist.core.metadata_values import DEFAULT_UNIT
from yt_playlist.core.activity import activity_for
from yt_playlist.repos.music_api import METRICS
from yt_playlist.library.music_api_composition import music_api
from yt_playlist.web.music_player import MusicPlayer
from yt_playlist.rec import access
from yt_playlist.rec import search_choices

LOCAL_HOSTS = {'localhost', '127.0.0.1', '::1'}


async def play_music(ctx, request, *, intent=None):
    if intent is None:
        intent = ctx.bridge.begin_playback_intent()
    try:
        if request.kind == 'album':
            # Acquisition reads on the worker executor; prepared tracklist
            # writes use its short finalizers before resolving the queue.
            prepared = activity_for(ctx).start_worker(music_api(ctx).queue,
                args=(request,), name='prepare album playback')
            queue = await asyncio.shield(asyncio.wrap_future(prepared))
        else:
            queue = await run_in_threadpool(music_api(ctx).queue, request)
        queue = queue[request.start_index:]
        if not queue:
            raise ValueError('The requested playlist position is unavailable')
    except ValueError as error:
        return {'status': 'unavailable', 'reason': str(error)}
    if not ctx.bridge.playback_intent_current(intent):
        return {'status': 'superseded'}
    opportunity = None
    if request.origin == 'search':
        opportunity = await run_in_threadpool(search_choices.choose, ctx.store,
            queue[0]['recordingId'], request.action_id, ctx.now_fn())
        queue[0] = {**queue[0], 'listeningChoice': opportunity}
    result = await ctx.music_player.play(queue)
    if result.get('status') == 'playing':
        await run_in_threadpool(search_choices.played, ctx.store, opportunity, queue[0], ctx.now_fn())
    return result


def build(ctx):
    router = APIRouter(prefix='/api/music')
    player = MusicPlayer()
    ctx.music_player = player

    def controller():
        return music_api(ctx)

    @router.get('/capabilities')
    def capabilities():
        return {'contract_version': 'tuneconsole.track.v1', 'metrics': sorted(METRICS),
                'metric_units': {name: DEFAULT_UNIT.get(name, 'fit') for name in sorted(METRICS)},
                'missing_values': 'Ranges exclude null values; sorting places them last.',
                'listening_days': 'Distinct account and calendar-day pairs with eligible listening evidence.',
                'playback': 'Requires an open TuneConsole player; YouTube also requires its connected extension.'}

    @router.post('/search')
    def search(request: SearchMusic):
        try:
            return controller().search(request)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.get('/tracks/{track_id}')
    def metadata(track_id: int):
        try:
            return controller().metadata(track_id)
        except ValueError as error:
            raise HTTPException(404, str(error)) from error

    @router.post('/playlists')
    def create_playlist(request: CreateMusicPlaylist):
        try:
            return controller().create_playlist(request)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.post('/play')
    async def play(request: PlayMusic):
        return await play_music(ctx, request)

    @router.post('/playlists/append')
    def append_playlist(request: AppendMusicPlaylist):
        try:
            return controller().append_playlist(request)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.post('/radio/start')
    async def start_radio(request: StartRadio):
        if not player.clients:
            return {'status': 'unavailable', 'reason': 'no_app_player'}
        try:
            data = await run_in_threadpool(controller().radio_seed, request)
        except (ValueError, access.AccessDenied) as error:
            return {'status': 'unavailable', 'reason': str(error)}
        # Local clients use the same audio-first orchestration as the seed UI.
        # Preparing the session here before sending to the browser would put
        # version scans and provider writes back in front of first playback.
        result = await player.play([], radio_request={**data, 'launch_id': uuid4().hex})
        return {**result, 'href': '/#radio'}

    @router.websocket('/player')
    async def player_socket(socket: WebSocket):
        host = socket.headers.get('host', '')
        origin = socket.headers.get('origin')
        try:
            parsed_host = urlsplit('http://' + host) if host else None
            if parsed_host is not None:
                _ = parsed_host.port
            hostname = parsed_host.hostname if parsed_host and parsed_host.netloc == host else None
            origin_host = urlsplit(origin).hostname if origin else None
        except ValueError:
            await socket.close(code=1008)
            return
        if hostname not in LOCAL_HOSTS or (origin and origin_host not in LOCAL_HOSTS):
            await socket.close(code=1008)
            return
        await socket.accept()
        player.connect(socket)
        try:
            while True:
                message = await socket.receive_json()
                if not isinstance(message, dict):
                    continue
                if message.get('type') == 'visibility':
                    player.visible(socket, message.get('visible') is True)
                elif message.get('type') == 'playback':
                    player.playback(socket, message.get('playlist'))
                elif message.get('status') in ('playing', 'dispatched', 'unavailable', 'busy', 'superseded'):
                    player.acknowledge(socket, message.get('id'), {
                        'status': message['status'], 'source': message.get('source'),
                        'source_id': message.get('source_id'), 'video_id': message.get('video_id'),
                        **{key: message[key] for key in ('episode_id', 'playlist_id') if key in message}})
        except (WebSocketDisconnect, ValueError):
            pass
        finally:
            player.disconnect(socket)

    return router
