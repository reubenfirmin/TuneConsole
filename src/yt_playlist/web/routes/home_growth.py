"""Local account-growth projection and the deferred, explicit Home choice."""
from fastapi import APIRouter, Depends, Response

from yt_playlist.library import vibes_access_composition
from yt_playlist.rec import account_growth, home_preferences
from yt_playlist.web.context import request_form


def build(ctx):
    router = APIRouter()

    @router.get('/home/vibes-access')
    def vibes_access():
        return {'allowed': vibes_access_composition.allowed(ctx.store, ctx.now_fn())}

    @router.get('/home/growth')
    def growth():
        now = ctx.now_fn()
        return account_growth.view(ctx.store, now)

    @router.post('/home/growth/format')
    def choose_format(form=Depends(request_form)):
        try:
            home_preferences.choose(ctx.store, form.get('format'), now=ctx.now_fn())
        except home_preferences.FormatNotReady as exc:
            return Response(str(exc), status_code=409)
        except ValueError as exc:
            return Response(str(exc), status_code=422)
        return Response(status_code=204)

    return router
