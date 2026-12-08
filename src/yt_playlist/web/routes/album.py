"""Album HTTP validation and presentation over complete application commands."""
import asyncio
import json
import re
import uuid
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field, PositiveInt
from starlette.concurrency import run_in_threadpool

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.activity import activity_for
from yt_playlist.core.worker_coordinator import URGENT
from yt_playlist.web.album_art import cover_and_mosaic
from yt_playlist.web.context import Ctx
from yt_playlist.util.navigation import playlist_url


class TrackPlaysRequest(BaseModel):
    recordings: list[PositiveInt] = Field(default_factory=list)
    videos: list[str] = Field(default_factory=list)


def build(ctx):
    router = APIRouter()
    commands = Ctx.album_commands(ctx)
    templates = ctx.templates

    def _needs_publish(browse):
        return (not commands.paused() and commands.catalog(browse) is None
                and not commands.collection.has_published_album_tracklist(browse))

    async def context(browse, opportunity, **kwargs):
        if await run_in_threadpool(_needs_publish, browse):
            prepared = activity_for(ctx).start_worker(commands.context,
                args=(browse, opportunity), kwargs={**kwargs, 'publish': True},
                name='prepare album page', priority=URGENT)
            return await asyncio.shield(asyncio.wrap_future(prepared))
        return await run_in_threadpool(commands.context, browse, opportunity, **kwargs)

    def rejected(code):
        return JSONResponse({'validation': code}, status_code=422, headers={'HX-Reswap': 'none'})

    @router.get('/album/track-plays')
    def track_plays(request: Request):
        videos = list(dict.fromkeys(filter(None, request.query_params.get('videos', '').split(','))))
        if any(len(video) > 128 for video in videos):
            raise HTTPException(400, 'Invalid track ID')
        return JSONResponse(dict(plays=commands.plays(videos)), headers={'Cache-Control': 'no-store'})

    @router.post('/album/track-plays')
    def recording_plays(selection: TrackPlaysRequest):
        videos = list(dict.fromkeys(filter(None, selection.videos)))
        if any(len(video) > 128 for video in videos):
            raise HTTPException(400, 'Invalid track ID')
        return JSONResponse(commands.track_plays(list(dict.fromkeys(selection.recordings)), videos),
                            headers={'Cache-Control': 'no-store'})

    @router.get('/album/inline')
    async def album_inline(request: Request, browse: str, opportunity: str = ''):
        return templates.TemplateResponse(request, '_partials/album_expansion.html',
            await context(browse, opportunity, inline=True))

    @router.get('/album')
    async def album_page(request: Request):
        browse = (request.query_params.get('browse') or '').strip()
        return templates.TemplateResponse(request, 'album.html', await context(
            browse, request.query_params.get('opportunity'), opened=True))

    @router.post('/album/feedback')
    async def album_feedback(request: Request):
        form = await request.form()
        try:
            await activity_for(ctx).to_thread(commands.set_feedback,
                (form.get('browse_id') or '').strip(), form.get('kind'), form.get('opportunity_id'))
        except ActionInputError as exc:
            return rejected(exc.code)
        except Exception:
            ctx.logger.exception('Album feedback failed')
            return Response(status_code=503, headers={'HX-Reswap': 'none'})
        return Response(status_code=204)

    @router.post('/album/play')
    async def album_play(request: Request):
        form = await request.form()
        browse = (form.get('browse_id') or '').strip()
        if not browse:
            return rejected('album_required')
        intent = commands.admit_play()
        try:
            listening = await activity_for(ctx).to_thread(commands.play, browse, form.get('opportunity_id'),
                (form.get('action_id') or uuid.uuid4().hex).strip(), intent)
        except Exception:
            ctx.logger.exception('Album playback failed: %s', browse)
            return Response(status_code=503, headers={'HX-Reswap': 'none'})
        if listening is None or not commands.play_is_current(intent):
            return Response(status_code=204)
        return Response(status_code=204, headers={'HX-Trigger': json.dumps({'album-play-started': listening})})

    @router.get('/album/{browse}/share.txt')
    def album_share(browse: str):
        try:
            title, videos = commands.share(browse)
        except ActionInputError as exc:
            ctx.logger.info('Album share unavailable for %r: %s', browse, exc)
            return Response(status_code=503, headers={'Cache-Control': 'no-store'})
        except Exception:
            ctx.logger.info('album share fetch failed for %r', browse, exc_info=True)
            return Response(status_code=503, headers={'Cache-Control': 'no-store'})
        safe = re.sub(r'[\\/:*?"<>|]', '_', title or 'album').strip() or 'album'
        ascii_name = safe.encode('ascii', 'ignore').decode() or 'album'
        return PlainTextResponse(f'# TuneConsole album: {browse}\n' +
            '\n'.join(f'https://music.youtube.com/watch?v={v}' for v in videos) + '\n',
            headers={'Content-Disposition': f'attachment; filename="{ascii_name}.txt"; filename*=UTF-8\'\'{quote(safe)}.txt'})

    async def row(request, browse, video):
        data = await run_in_threadpool(Ctx.library_actions(ctx).album_row, browse, video)
        return templates.TemplateResponse(request, '_partials/album_track_row.html', data) if data else Response(status_code=204)

    async def edit(request, browse, field):
        form = await request.form()
        video = (form.get('video_id') or '').strip()
        try:
            await activity_for(ctx).to_thread(Ctx.library_actions(ctx).edit_field,
                video, field, (form.get(field) or '').strip())
        except ActionInputError as exc:
            return rejected(exc.code)
        except Exception:
            ctx.logger.exception('Album track %s edit failed for %s', field, video)
            return Response(status_code=503, headers={'HX-Reswap': 'none'})
        return await row(request, browse, video)

    @router.post('/album/{browse}/track-genre')
    async def album_set_track_genre(browse: str, request: Request):
        return await edit(request, browse, 'genre')

    @router.post('/album/{browse}/track-year')
    async def album_set_track_year(browse: str, request: Request):
        return await edit(request, browse, 'year')

    @router.post('/album/create-playlist')
    async def album_create_playlist(request: Request):
        form = await request.form()
        browse, name = (form.get('browse_id') or '').strip(), (form.get('name') or '').strip()
        if not browse:
            return rejected('album_required')
        try:
            from yt_playlist.composition.music_api_composition import music_api
            result = await activity_for(ctx).to_thread(commands.create_playlist, browse, name, music_api(ctx))
        except ActionInputError as exc:
            return rejected(exc.code)
        except Exception:
            ctx.logger.exception('create playlist from album %r failed', browse)
            return Response(status_code=503, headers={'HX-Reswap': 'none'})
        return Response(headers={'HX-Redirect': result['href']})

    @router.post('/album/{browse}/enrich')
    def album_enrich(browse: str):
        return JSONResponse(dict(job_id=Ctx.enrichment_commands(ctx).start(album_browse=browse).id))

    def conflicts(request, browse):
        return templates.TemplateResponse(request, '_partials/conflicts_modal.html',
            {**Ctx.enrichment_commands(ctx).conflicts(album_browse=browse), 'resolve_url': f'/album/{browse}/conflicts/resolve'})

    @router.get('/album/{browse}/conflicts')
    def album_conflicts(request: Request, browse: str):
        return conflicts(request, browse)

    @router.post('/album/{browse}/conflicts/resolve')
    async def album_resolve_conflicts(request: Request, browse: str):
        form = await request.form()
        await activity_for(ctx).to_thread(Ctx.enrichment_commands(ctx).resolve_many, list(form.multi_items()))
        data = await run_in_threadpool(Ctx.enrichment_commands(ctx).conflicts, album_browse=browse)
        return templates.TemplateResponse(request, '_partials/conflicts_modal.html',
            {**data, 'resolve_url': f'/album/{browse}/conflicts/resolve'})

    return router
