"""A song's metadata, collection context, actions and listening evidence."""
import re
from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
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
                             player_video: str = Form('', max_length=128),
                             player_brand: str = Form('', max_length=128),
                             listening_choice: str = Form('', max_length=80)):
        from yt_playlist.web.context import Ctx
        return await Ctx.playback_commands(ctx).rate_recording(
            recording_id, status, advance=advance,
            player_target=(player_video, player_brand) if player_video else None,
            listening_choice=listening_choice)

    def _history_version(history):
        times = history.get('listening_times') or ()
        return f'{len(times)}:{times[-1] if times else 0}'

    def render_track(request, track, known):
        video = track.get('source_key') or track['video_id']
        local_id = track.get('local_id')
        local = request.app.state.local_music.catalog['tracks'].get(local_id) if local_id else None
        browse = track.get('album_browse')
        from yt_playlist.web.context import Ctx
        playlist_ids = [p['id'] for p in track['playlists']]
        with ctx.store.read_view() as reader:
            history = track_detail.history(reader, video, track if known else None)
            profile, sources, truncated = track_detail.profile_evidence(reader, track, known)
            relationships = (reader.tracks.recording_relationships(
                video, local=bool(local), include_works=False, now=ctx.now()) if known else None)
            rating = reader.tracks.recording_rating_status(track['recording_id']) if known else 'INDIFFERENT'
            playlists = Ctx.playlist_queries(ctx).listing(playlist_ids=playlist_ids, reader=reader)
            variants = track_detail.variants(reader, track, relationships) if known else []
            metadata_sources = reader.enrichment_reports.track_metadata_provenance(track) if known else []
            track.pop('_metadata_entries', None)
            saved_album = bool(browse and browse in reader.collection.saved_album_ids(browse_ids=(browse,)))
            albums = reader.tracks.recording_albums(
                [track['recording_id'], *(row['recording_id'] for row in variants)]) if known else []
            album_browses = [bid for bid in (browse, *(a.get('browse') for a in albums)) if bid]
            saved_owners = reader.collection.saved_album_owners(browse_ids=album_browses)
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
            'history_version': _history_version(history),
            'musical': describe(profile, sources, truncated=truncated),
            'variant_tracks': variants,
            'metadata_sources': metadata_sources,
            'playlist_rows': playlists['rows'], 'has_groups': playlists['has_groups'],
            'albums': albums, 'saved_owners': saved_owners,
            'saved': saved_album,
            'is_owned_youtube_album': bool(browse and is_owned_youtube_album(browse)),
        })

    @router.get('/track/recording/{recording_id}/history')
    def recording_history(request: Request, recording_id: int, v: str = ''):
        client_version = v or request.headers.get('X-History-Version', '')
        with ctx.store.read_view() as reader:
            if client_version:
                version = reader.tracks.track_play_ledger_version(
                    recording_id, limit=track_detail.HISTORY_LEDGER_LIMIT)
                if version is None:
                    raise HTTPException(404, 'Track not found')
                if version == client_version:
                    return Response(status_code=204)
            if not (track := reader.tracks.recording_detail(recording_id)):
                raise HTTPException(404, 'Track not found')
            history = track_detail.history(reader, None, track)
        version = _history_version(history)
        if client_version and client_version == version:
            return Response(status_code=204)
        return ctx.templates.TemplateResponse(request, '_partials/track_history.html',
                                              {**history, 'history_version': version})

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
            video, local=bool(track.get('local_id')), include_works=False, now=ctx.now())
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

    @router.get('/track/{video_id}/history')
    def track_history(request: Request, video_id: str, v: str = ''):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', video_id):
            raise HTTPException(404, 'Track not found')
        client_version = v or request.headers.get('X-History-Version', '')
        # Poll local listening evidence only. Opening a preview or pressing Play cannot create it.
        with ctx.store.read_view() as reader:
            identity = reader.tracks.recording_for_source(video_id)
            if client_version:
                version = (reader.tracks.track_play_ledger_version(identity, limit=track_detail.HISTORY_LEDGER_LIMIT)
                           if identity else '0:0') or '0:0'
                if version == client_version:
                    return Response(status_code=204)
            track = reader.tracks.recording_detail(identity) if identity else None
            history = track_detail.history(reader, video_id, track)
        version = _history_version(history)
        if client_version and client_version == version:
            return Response(status_code=204)
        return ctx.templates.TemplateResponse(request, '_partials/track_history.html',
                                              {**history, 'history_version': version})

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
