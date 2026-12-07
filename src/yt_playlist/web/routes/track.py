"""A song's metadata, collection context, actions and listening evidence."""
import re
from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool

from yt_playlist.core.activity import activity_for
from yt_playlist.library import track_detail
from yt_playlist.library.album_fetch import is_owned_youtube_album
from yt_playlist.util.navigation import track_url
from yt_playlist.util.thumbnails import detail_thumb
from yt_playlist.web.context import is_htmx
from yt_playlist.web.musical_evidence import describe


def build(ctx):
    router = APIRouter()

    def recording_rating(track):
        return ctx.store.tracks.recording_rating_status(track['recording_id'])

    @router.get('/track/recording/{recording_id}/rating')
    def read_recording_rating(recording_id: int):
        if not (track := ctx.store.tracks.recording_detail(recording_id)):
            raise HTTPException(404, 'Track not found')
        return {'recording_id': track['recording_id'], 'status': recording_rating(track)}

    @router.post('/track/recording/{recording_id}/rating')
    async def rate_recording(request: Request, recording_id: int,
                             status: Literal['LIKE', 'DISLIKE', 'INDIFFERENT'] = Form(),
                             advance: bool = Form(True),
                             listening_choice: str = Form('', max_length=80)):
        from yt_playlist.web.context import Ctx
        return await Ctx.playback_commands(ctx).rate_recording(
            recording_id, status, advance=advance,
            listening_choice=listening_choice)

    def render_track(request, track, known):
        catalog = request.app.state.local_music.catalog
        video = track.get('source_key') or track['video_id']
        local = catalog['tracks'].get(track.get('local_id'))
        history = track_detail.history(ctx.store, video, track if known else None)
        profile, sources, truncated = track_detail.profile_evidence(ctx.store, track, known)
        browse = track.get('album_browse')
        relationships = (ctx.store.tracks.recording_relationships(
            video, local=bool(local), include_works=False) if known else None)
        rating = recording_rating(track) if known else 'INDIFFERENT'
        from yt_playlist.web.context import Ctx
        playlists = Ctx.playlist_queries(ctx).listing(playlist_ids=[p['id'] for p in track['playlists']])
        variants = track_detail.variants(ctx.store, track, relationships) if known else []
        metadata_sources = ctx.store.enrichment_reports.track_metadata_provenance(track) if known else []
        track.pop('_metadata_entries', None)
        saved_album = bool(browse and browse in ctx.store.collection.saved_album_ids())
        albums = ctx.store.tracks.recording_albums(
            [track['recording_id'], *(row['recording_id'] for row in variants)]) if known else []
        if not albums and (track.get('album') or browse):
            albums = [{'album': track.get('album') or 'Album', 'browse': browse,
                       'saved': saved_album,
                       'owned': bool(browse and is_owned_youtube_album(browse)), 'thumb': track.get('thumbnail')}]
        return ctx.templates.TemplateResponse(request, 'track.html', {
            'track': track, 'cover': detail_thumb(track.get('thumbnail')), 'known': known,
            'rating': rating, 'video_id': video,
            # Unidentified files have a temporary recording identity too.
            'can_like': known and (bool(track['rating_video_id']) or not track['identity_key'].startswith('@local-recording:')),
            'ledger': history['ledger'], 'listening_times': history['listening_times'],
            'musical': describe(profile, sources, truncated=truncated),
            'variant_tracks': variants,
            'metadata_sources': metadata_sources,
            'playlist_rows': playlists['rows'], 'has_groups': playlists['has_groups'],
            'albums': albums, 'saved_owners': ctx.store.collection.saved_album_owners(),
            'saved': saved_album,
            'is_owned_youtube_album': bool(browse and is_owned_youtube_album(browse)),
        })

    @router.get('/track/recording/{recording_id}/history')
    def recording_history(request: Request, recording_id: int):
        if not (track := ctx.store.tracks.recording_detail(recording_id)):
            raise HTTPException(404, 'Track not found')
        return ctx.templates.TemplateResponse(request, '_partials/track_history.html',
                                              track_detail.history(ctx.store, None, track))

    @router.get('/track/recording/{recording_id}')
    def recording_page(request: Request, recording_id: int):
        if not (track := ctx.store.tracks.recording_detail(recording_id)):
            raise HTTPException(404, 'Track not found')
        if track['recording_id'] != recording_id:
            return RedirectResponse(track_url(track), status_code=303)
        return render_track(request, track, True)

    @router.post('/track/recording/{recording_id}/source/{source_id}/{action}')
    def source_link(request: Request, recording_id: int, source_id: int,
                    action: Literal['unlink', 'undo'], token: str = Form(max_length=40)):
        track = ctx.store.tracks.recording_detail(recording_id)
        if not track:
            # A repeated request can reference the now-empty recording the
            # source left. Reconcile the source's current page; the saved token
            # below still prevents replaying a stale decision.
            current = ctx.store.tracks.recording_for_entry(source_id)
            track = ctx.store.tracks.recording_detail(current) if current else None
        if not track:
            raise HTTPException(404, 'Track not found')
        video = track.get('source_key') or track['video_id']
        relationships = ctx.store.tracks.recording_relationships(
            video, local=bool(track.get('local_id')), include_works=False)
        variants = track_detail.variants(ctx.store, track, relationships)
        source = next((row for row in variants if row['id'] == source_id
                       and row.get('source_link', {}).get('action') == action
                       and row['source_link']['token'] == token), None)
        if source:
            try:
                track_detail.change_source_link(ctx.store, request.app.state.local_music, source, action, now=ctx.now())
            except ValueError:
                # Reconcile a stale/uncertain request with current saved state;
                # never replay the inverse decision against a newer association.
                ctx.logger.info('Track source link changed before the request completed', exc_info=True)
        current = ctx.store.tracks.recording_for_source(video) or recording_id
        track = ctx.store.tracks.recording_detail(current)
        if is_htmx(request):
            response = render_track(request, track, True)
            response.headers['HX-Replace-Url'] = track_url(track)
            return response
        return RedirectResponse(track_url(track), status_code=303)

    def local_rating(request, media_id):
        music = request.app.state.local_music
        track = music.catalog['tracks'].get(media_id)
        if not track:
            raise HTTPException(404, 'Track not found')
        reference = track['recordingReference']
        return reference, ctx.store.tracks.recording_rating_status(track['recordingId'])

    @router.get('/track/{video_id}/local-rating')
    def read_local_rating(request: Request, video_id: str):
        reference, status = local_rating(request, video_id)
        return {'recording': reference, 'status': status}

    @router.post('/track/{video_id}/local-rating')
    async def update_local_rating(request: Request, video_id: str, recording: str = Form(max_length=36),
                            status: Literal['LIKE', 'DISLIKE', 'INDIFFERENT'] = Form()):
        music = request.app.state.local_music

        def source():
            return music.catalog['tracks'].get(video_id)

        track = await run_in_threadpool(source)
        if not track or track['recordingReference'] != recording:
            raise HTTPException(409, 'The recording changed')
        from yt_playlist.web.context import Ctx
        result = await Ctx.playback_commands(ctx).rate_recording(track['recordingId'], status, advance=False)
        status = await run_in_threadpool(ctx.store.tracks.recording_rating_status, track['recordingId'])
        return {**result, 'status': status}

    @router.get('/track/{video_id}/history')
    def track_history(request: Request, video_id: str):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', video_id):
            raise HTTPException(404, 'Track not found')
        # Poll local listening evidence only. Opening a preview or pressing Play cannot create it.
        identity = ctx.store.tracks.recording_for_source(video_id)
        track = ctx.store.tracks.recording_detail(identity) if identity else None
        return ctx.templates.TemplateResponse(request, '_partials/track_history.html',
                                              track_detail.history(ctx.store, video_id, track))

    # Register this after the existing /track/... literal and action routes.
    @router.get('/track/{video_id}')
    def track_page(request: Request, video_id: str):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', video_id):
            raise HTTPException(404, 'Track not found')
        if recording := ctx.store.tracks.recording_for_source(video_id):
            return RedirectResponse(track_url({'recording_id': recording}), status_code=303)
        track, known = track_detail.detail(ctx.store, ctx.client_provider, video_id,
                                           request.query_params, ctx.logger)
        return render_track(request, track, known)

    return router
