"""Albums and Artists tabs (playlists and saved albums) + save/unsave album."""
from yt_playlist.core.activity import activity_for
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.web.context import Ctx

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse


def build(ctx) -> APIRouter:
    router = APIRouter()
    store, templates = ctx.store, ctx.templates

    @router.get("/albums")
    def albums_page(request: Request, page: int = Query(1, ge=1)):
        view = request.query_params.get('view') or 'playlists'
        per_page = 100
        if view != 'saved':
            data = Ctx.collection_commands(ctx).albums('playlists')
            all_albums = data.get('albums') or []
            total = len(all_albums)
            pages = max(1, (total + per_page - 1) // per_page)
            page = min(page, pages)
            start = (page - 1) * per_page
            data['albums'] = all_albums[start:start + per_page]
            data.update(page=page, pages=pages, total=total, view='playlists')
        else:
            with store.read_view(pinned=True) as reader:
                data = Ctx.collection_commands(ctx, reader=reader).albums("saved")
            saved = data.get('saved')
            if saved is not None:
                total = len(saved)
                pages = max(1, (total + per_page - 1) // per_page)
                page = min(page, pages)
                start = (page - 1) * per_page
                saved_slice = saved[start:start + per_page]
                data['saved'] = saved_slice
                data.update(page=page, pages=pages, total=total)
                request.state.album_artist_credits = store.artists.album_navigation_credits(
                    row.get('browse') for row in saved_slice)
            else:
                data.update(page=1, pages=1, total=0)
        return templates.TemplateResponse(request, "albums.html", data)

    @router.get("/artists")
    def artists_page(request: Request, page: int = Query(1, ge=1)):
        per_page = 100
        all_artists = Ctx.collection_commands(ctx).artists()
        total = len(all_artists)
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        start = (page - 1) * per_page
        return templates.TemplateResponse(request, "artists.html", {
            'artists': all_artists[start:start + per_page],
            'page': page, 'pages': pages, 'total': total,
        })

    async def change(request, *, saved):
        form = await request.form()
        browse_id = (form.get("browse_id") or "").strip()
        if not browse_id:
            return JSONResponse({'outcome': 'rejected'}, status_code=422)
        commands = Ctx.collection_commands(ctx)
        try:
            try:
                accounts = [int(value) if value else None for value in form.getlist('identity_id')]
            except ValueError:
                raise ActionInputError('account_invalid') from None
            if saved:
                if len(accounts) > 1:
                    raise ActionInputError('account_invalid')
                account_id = accounts[0] if accounts else None
                await activity_for(ctx).to_thread(commands.save, browse_id, form.get('opportunity_id'), account_id)
            else:
                await activity_for(ctx).to_thread(commands.remove, browse_id, accounts or None)
        except ActionInputError:
            ctx.logger.info('Album library change rejected for %s', browse_id, exc_info=True)
            return JSONResponse(dict(commands.state(browse_id), outcome='rejected'), status_code=422)
        except Exception:  # noqa: BLE001
            ctx.logger.exception('Album library change unconfirmed for %s', browse_id)
            return JSONResponse({'outcome': 'pending'}, status_code=202)
        return dict(commands.state(browse_id), outcome='confirmed')

    @router.post('/collection/save-album')
    async def save_album(request: Request):
        return await change(request, saved=True)

    @router.post('/collection/unsave-album')
    async def unsave_album(request: Request):
        return await change(request, saved=False)

    @router.get('/collection/album-state')
    async def album_state(browse_id: str, identity_id: int | None = None,
                          saved: bool | None = None, opportunity_id: str | None = None):
        commands = Ctx.collection_commands(ctx)
        try:
            if saved is None:
                result = await activity_for(ctx).to_thread(commands.prepare, browse_id)
            elif identity_id is None:
                # Local memberships need no provider. A remote check always names
                # its original account, including after that account disconnects.
                result = dict(commands.state(browse_id), outcome='pending')
                if browse_id.startswith('local-') and result['saved'] == saved:
                    result['outcome'] = 'confirmed'
            else:
                result = await activity_for(ctx).to_thread(commands.reconcile, browse_id,
                    saved=saved, account_id=identity_id, opportunity=opportunity_id)
        except Exception:  # noqa: BLE001
            ctx.logger.info('Album library check unavailable for %s', browse_id, exc_info=True)
            result = {'outcome': 'pending'}
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    return router
