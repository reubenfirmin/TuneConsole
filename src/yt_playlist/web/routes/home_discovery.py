"""Prepared discovery/story reads and explicit visible-story measurements."""
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from yt_playlist.core.activity import work_budget
from yt_playlist.core.db_reads import READ_SECONDS
from yt_playlist.rec import access, album_tuning, home_prepared, story_rules
from yt_playlist.web import artist_links
from yt_playlist.web.context import request_form
from yt_playlist.web.commands import journal_endpoint
from yt_playlist.web.routes.home_access import guard, state as growth_state
from yt_playlist.controllers.album_menu import familiarity as _familiarity
from yt_playlist.composition.home_album_composition import album_menu
from yt_playlist.composition.home_query_composition import navigation, panel_access


class StoryImpressions(BaseModel):
    subjects: list[str] = Field(max_length=story_rules.MAX_STORIES)


class ChoiceResponse(BaseModel):
    opportunity_id: str = Field(max_length=64)
    option_id: str = Field(max_length=512)
    kind: str = Field(max_length=20)


class ChoiceResponseBatch(BaseModel):
    items: list[ChoiceResponse] = Field(max_length=64)


def story_fragment(ctx, request):
    """Render the prepared story pool after the caller establishes access."""
    context = navigation(ctx).story_query(ctx.now_fn())
    cards, preparing = context['cards'], context['preparing']
    if cards or preparing:
        artist_links.preload(
            request, ctx.store.artists,
            tracks=[song for card in cards for song in (card.get('songs') or ())],
        )
        return ctx.templates.TemplateResponse(request, "_partials/into_recently.html", context)
    return Response(status_code=200)


def album_context(ctx, views, now):
    return menu_commands(ctx, views).query(now)


def menu_commands(ctx, views):
    return album_menu(views.store, views.writer, now_playing=lambda: ctx.bridge.now_playing or {},
                      worker_available=ctx.rec_worker is not None, logger=ctx.logger)


def build(ctx, views):
    router = APIRouter()
    store, now_fn, templates = ctx.store, ctx.now_fn, ctx.templates
    menu = menu_commands(ctx, views)
    commands = navigation(ctx)

    @router.post("/home/format", status_code=204)
    def home_format(request: Request, form=Depends(request_form)):
        preference, panel = form.get("format"), form.get("panel")
        status = commands.choose(preference, panel, lambda: growth_state(ctx, request),
                                 panel_access=lambda panel: panel_access(ctx, panel))
        return Response('Wait until all three listening formats are ready.' if status == 409 and preference is not None
                        else '', status_code=status,
                        headers={'X-App-Asset-Version': str(templates.env.globals['asset_v'])})

    @router.get("/home/album-choices", dependencies=[Depends(guard(ctx, 'album-choices'))])
    def home_album_choices(request: Request):
        data = album_context(ctx, views, now_fn())
        artist_links.preload(request, store.artists, albums=data.get('albums') or ())
        return templates.TemplateResponse(request, "_partials/album_choices.html", data)

    @router.post('/home/album-choices/tune', dependencies=[Depends(guard(ctx, 'album-choices'))])
    def tune_album_choices(request: Request, form=Depends(request_form)):
        try:
            reset = form.get('reset') == '1'
            values = {} if reset else {axis['key']: float(form[axis['key']]) / 100 for axis in album_tuning.AXES}
            menu.tune(now_fn(), values, form.getlist('genre'), reset=reset, previous=form.get('opportunity_id', ''))
        except (KeyError, ValueError, TypeError):
            return Response('Choose valid album controls', status_code=422)
        return home_album_choices(request)

    @router.get('/home/album-notes', dependencies=[Depends(guard(ctx, 'album-choices'))])
    def home_album_notes(request: Request, browse: str, opportunity: str = '', attempt: int = 0):
        context = menu.note(browse, now_fn(), opportunity, attempt)
        if context is None:
            return Response(status_code=404)
        return templates.TemplateResponse(request, '_partials/album_notes.html', context)

    @router.post("/home/listening-response", status_code=204)
    @journal_endpoint
    def listening_response(event: ChoiceResponse | ChoiceResponseBatch):
        if isinstance(event, ChoiceResponseBatch):
            items = [(item.opportunity_id, item.option_id, item.kind) for item in event.items]
            if not commands.response_batch(items, now_fn()):
                return Response(status_code=400)
            return Response(status_code=204)
        if not commands.response(event.opportunity_id, event.option_id, event.kind, now_fn()):
            return Response(status_code=400)
        return Response(status_code=204)

    @router.get("/home/into-recently", dependencies=[Depends(guard(ctx, 'recent'))])
    def home_into_recently(request: Request):
        """Read worker-prepared stories; the request only rotates the already decorated pool."""
        return story_fragment(ctx, request)

    @router.post("/home/into-recently/impressions", status_code=204)
    @journal_endpoint
    def story_impressions(visible: StoryImpressions):
        with work_budget(READ_SECONDS):
            if not panel_access(ctx, 'recent'):
                raise HTTPException(409, access.DENIED_MESSAGE)
            commands.story_impressions(visible.subjects, now_fn())
        return Response(status_code=204)

    @router.get("/home/discovery", dependencies=[Depends(guard(ctx, 'discover'))])
    def home_discovery(request: Request):
        data = views.discovery_context(now_fn())
        artist_links.preload(
            request, store.artists,
            albums=data.get('discovery_albums') or (),
            artist_ids=[a.get('artist_id') for a in data.get('discovery_artists') or ()],
            tracks=data.get('discovery_tracks') or (),
        )
        return templates.TemplateResponse(request, "_partials/home_discovery.html", data)

    @router.get("/home/discover", dependencies=[Depends(guard(ctx, 'discover'))])
    def home_discover(request: Request):
        # From the accumulating discovery pool: recency-biased, repeat-aware, filled in by the
        # background scan of every artist you're interested in (not a top-10 overwrite).
        now = now_fn()
        selection = views.discovery_context(now, request, sections=('albums',))
        albums = selection["discovery_albums"]
        artist_links.preload(request, store.artists, albums=albums)
        return templates.TemplateResponse(request, "_partials/discover.html",
                                          {"albums": albums, "discovery_offer_id": selection['discovery_offer_id'],
                                           "building": not albums and views.busy(),
                                           "stale": bool(albums) and views.busy()})

    @router.get("/home/new-artists", dependencies=[Depends(guard(ctx, 'discover'))])
    def home_new_artists(request: Request):
        # From the accumulating new-artist pool: best taste-fit first, de-prioritizing recently-shown.
        now = now_fn()
        selection = views.discovery_context(now, request, sections=('artists',))
        artists = selection["discovery_artists"]
        artist_links.preload(
            request, store.artists,
            artist_ids=[a.get('artist_id') for a in artists],
        )
        return templates.TemplateResponse(request, "_partials/new_artists.html",
                                          {"artists": artists, "discovery_offer_id": selection['discovery_offer_id'],
                                           "building": not artists and views.busy(),
                                           "stale": bool(artists) and views.busy()})

    return router

