"""Home HTTP resources render a complete detached page model."""
from fastapi import APIRouter, BackgroundTasks, Request, Response
from jinja2.meta import find_referenced_templates

from yt_playlist.controllers.home_query import PANELS, PanelLocked
from yt_playlist.composition.home_query_composition import open_home
from yt_playlist.web.home_timing import opening
from yt_playlist.web.radio_projection import home_view as radio_home_view
from yt_playlist.web.routes.home_artist_start import build as _build_artist_start
from yt_playlist.web.routes.home_board import build as _build_board
from yt_playlist.web.routes.home_discovery import build as _build_discovery
from yt_playlist.web.routes.home_generation import build as _build_generation
from yt_playlist.web.routes.home_growth import build as _build_growth
from yt_playlist.web.routes.home_onboarding import build as _build_onboarding
from yt_playlist.web.routes.home_tuning import build as _build_tuning
from yt_playlist.web.routes.home_tv import build as _build_tv
from yt_playlist.web.routes.home_views import HomeViews, PoolJobs, after_response, card_view, prepare_attempt
from yt_playlist.web.update_labels import update_instruction
from yt_playlist.web import artist_links
from yt_playlist.web.artist_links import navigation, radio_navigation


_TEMPLATE_REFERENCES: dict[tuple[str, str], tuple[str, ...]] = {}


def _referenced_templates(environment, name, source):
    key = (name, source)
    refs = _TEMPLATE_REFERENCES.get(key)
    if refs is None:
        refs = tuple(ref for ref in find_referenced_templates(environment.parse(source)) if ref)
        if len(_TEMPLATE_REFERENCES) > 512:
            _TEMPLATE_REFERENCES.clear()
        _TEMPLATE_REFERENCES[key] = refs
    return refs


def preload_templates(environment):
    """Compile Home and its static includes before the server accepts a visit."""
    pending = ['home.html']
    visited = set()
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        environment.get_template(name)
        source, _, _ = environment.loader.get_source(environment, name)
        pending.extend(_referenced_templates(environment, name, source))


def _preload_home_artists(request, artists, model):
    tracks = [
        *[track for card in (model.get('protos') or ()) for track in (card.get('tracks') or ())],
        *[track for slot in (model.get('slots') or ()) if slot.get('proto')
          for track in (slot['proto'].get('tracks') or ())],
        *(model.get('discovery_tracks') or ()),
        *(model.get('rediscover_tracks') or ()),
        *[track for playlist in (model.get('rediscover') or ()) for track in (playlist.get('tracks') or ())],
        *[song for card in ((model.get('story_board') or {}).get('cards') or ())
          for song in (card.get('songs') or ())],
    ]
    albums = [
        *(model.get('discovery_albums') or ()),
        *(model.get('rediscover_albums') or ()),
        *((model.get('album_board') or {}).get('albums') or ()),
    ]
    artist_ids = [artist.get('artist_id') for artist in (model.get('discovery_artists') or ())]
    if tracks or albums or artist_ids:
        artist_links.preload(request, artists, tracks=tracks, albums=albums, artist_ids=artist_ids)


def page_view(model, artists):
    update = model['backend_update']
    if update is not None:
        command, link = update_instruction(update['kind'])
        update = {**update, 'command': command, 'link': link}
    bootstrap = model['radio_bootstrap']
    if bootstrap:
        bootstrap = radio_home_view({**bootstrap, 'state': radio_navigation(bootstrap['state'], artists)})
    return {**card_view(model), 'backend_update': update, 'artist_links': navigation(artists),
            'radio_bootstrap': bootstrap}


def build(ctx) -> APIRouter:
    router = APIRouter()
    views = HomeViews(ctx)
    router.include_router(_build_board(ctx, views))
    router.include_router(_build_tuning(ctx, views))
    router.include_router(_build_discovery(ctx, views))
    router.include_router(_build_onboarding(ctx))
    router.include_router(_build_artist_start(ctx))
    router.include_router(_build_growth(ctx))
    router.include_router(_build_generation(ctx))
    router.include_router(_build_tv(ctx))

    @router.get('/')
    def home_page(request: Request, background: BackgroundTasks, panel: str | None = None, fragment: bool = False):
        if fragment and panel not in PANELS:
            return Response(status_code=404)

        def defer(label, operation, *args):
            background.add_task(after_response, ctx, label, operation, args)

        try:
            with opening() as timing:
                now = ctx.now_fn()
                with open_home(
                    ctx, now, jobs=PoolJobs(ctx), timing=timing, defer=defer,
                    requested=panel if panel in PANELS else None, fragment=fragment,
                    launch=request.query_params.get('radio_playlist'), flash=request.query_params.get('flash'),
                    toast=request.query_params.get('toast'), attempt=prepare_attempt(request),
                ) as (model, reader):
                    request.state.account_growth = model['growth']
                    _preload_home_artists(request, reader.artists, model)
                    local_music = request.app.state.local_music
                    context = {**page_view(model, reader.artists), 'home_fragment': fragment,
                               'has_local_starter': (
                                   not fragment and bool(model.get('onboarding'))
                                   and reader.tracks.local_sources.has_present_local_sources()
                                   and not ctx.clients()
                                   and bool(local_music.catalog['entries'])
                               ),
                               'show_acoustid_nudge': local_music.acoustid_reminder_due(reader.settings, now)}
                    template = '_partials/home_panel.html' if fragment else 'home.html'
                    with timing.measure('template'):
                        request.state.home_shell = reader, defer
                        try:
                            response = ctx.templates.TemplateResponse(request, template, context, background=background)
                            if fragment:
                                response.headers['X-App-Asset-Version'] = str(ctx.templates.env.globals['asset_v'])
                            return response
                        finally:
                            del request.state.home_shell
        except PanelLocked:
            return Response(status_code=409)

    @router.get('/privacy')
    def privacy(request: Request):
        return ctx.templates.TemplateResponse(request, 'privacy.html', {})

    return router
