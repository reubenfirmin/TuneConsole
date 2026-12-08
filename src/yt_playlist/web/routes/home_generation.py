"""Start chosen audio first; save complete Home mixes on a worker."""
import asyncio
import json
import threading
import time
from concurrent.futures import Future

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.activity import activity_for
from yt_playlist.core.worker_coordinator import INTERACTIVE
from yt_playlist.library import generated_acquisition as playlist_generated
from yt_playlist.web.context import is_htmx, request_form
from yt_playlist.core.music_api_contract import PlayMusic
from yt_playlist.composition.music_api_composition import music_api
from yt_playlist.web.first_song_playlist import create_provisional_playlist


def build(ctx):
    router = APIRouter()
    templates = ctx.templates
    # Provisional provider playlists by launch ID, retained only until the
    # same launch's local save adopts them. Losing this on restart just means
    # the ordinary mirror pass creates its own copy.
    provisional = {}
    # The seed and the save are issued together. The save adopts the seed's
    # provisional playlist, so it waits (bounded) for that one create to settle.
    seeding = {}
    provisional_lock = threading.Lock()

    @router.post('/home/generate/seed')
    async def generated_seed(request: Request):
        from yt_playlist.core.db_context import RequestRead
        from yt_playlist.library.generated_playback import first_entry
        data = await request.json()
        tracks = data.get('tracks') if isinstance(data, dict) else None
        if not isinstance(tracks, list) or not tracks:
            return {'ok': False}

        launch_id, name = data.get('launch_id'), data.get('name')
        launch_id = launch_id if isinstance(launch_id, str) and 1 <= len(launch_id) <= 64 else None
        title = name.strip()[:150] if isinstance(name, str) and name.strip() else 'Mix Tape'

        pending = None
        if launch_id:
            with provisional_lock:
                while len(seeding) >= 16:
                    seeding.pop(next(iter(seeding)))
                pending = seeding[launch_id] = Future()

        def resolve():
            try:
                return resolve_entry()
            finally:
                if pending is not None and not pending.done():
                    with provisional_lock:
                        created = provisional.get(launch_id)
                    pending.set_result(created)

        def resolve_entry():
            with RequestRead(ctx.store).entered():
                entry = first_entry(ctx.store, music_api(ctx), tracks)
            if launch_id and entry.get('source') == 'youtube' and entry.get('videoId'):
                # The mix plays from its own playlist, not a one-song Mix: one
                # bounded create holding the first song, then no further wait.
                # The later save adopts it; a slow create plays the bare song.
                created = create_provisional_playlist(
                    activity_for(ctx), ctx.store.playlists,
                    lambda: ctx.client_provider() or {}, title, entry['videoId'])
                if created:
                    with provisional_lock:
                        while len(provisional) >= 16:
                            provisional.pop(next(iter(provisional)))
                        provisional[launch_id] = created
                    entry = {**entry, 'nativePlaylist': created['provider_id'], 'nativeIndex': 0}
            return entry
        try:
            return {'ok': True, 'entry': await run_in_threadpool(resolve)}
        except (ValueError, ActionInputError):
            return {'ok': False}

    @router.post('/home/generate/reconcile')
    async def reconcile_generated(form=Depends(request_form)):
        """Look up the local save receipt after a lost browser response."""
        if launch_id := form.get('launch_id'):
            receipt = ctx.jobs.latest('mix_save_receipt', launch_id)
            if receipt and not receipt.done:
                return JSONResponse({'pending': True})
            return JSONResponse(receipt.result if receipt else None)
        return JSONResponse(None)

    @router.post("/home/generate")
    async def home_generate(request: Request, form=Depends(request_form)):
        # Seed playback has already been dispatched by the shared player.
        # Creation may load metadata or version evidence; keep it off the
        # frontend writer queue even though this request awaits its save result.
        receipt = None
        arrived = time.perf_counter()
        ctx.logger.info('Mix save received: launch=%s', form.get('launch_id'))
        if (is_htmx(request) and form.get('mix_card') == '1'
                and (launch_id := form.get('launch_id'))):
            receipt = ctx.jobs.latest('mix_save_receipt', launch_id)
            if receipt is not None:
                return await asyncio.shield(asyncio.wrap_future(receipt.future))
            receipt = ctx.jobs.create(kind='mix_save_receipt')
            receipt.parameters = launch_id
        commands = ctx.generated_playlists()
        intent = ctx.bridge.current_playback_intent()

        def run():
            try:
                started = time.perf_counter()
                try:
                    return generate(request, form, commands, intent, receipt)
                finally:
                    ctx.logger.info('Mix save timing: queued=%.2fs ran=%.2fs',
                                    started - arrived, time.perf_counter() - started)
            finally:
                if receipt is not None:
                    receipt.done = True

        future = activity_for(ctx).start_worker(run, worker='create generated playlist', priority=INTERACTIVE)
        if receipt is not None:
            receipt.future = future
        return await asyncio.shield(asyncio.wrap_future(future))

    def generate(request, form, commands, intent, receipt):
        """Save the surviving mix rows and hand off to the appropriate player."""
        name = (form.get("name") or "").strip()
        try:
            tracks = json.loads(form.get("tracks") or "[]")
        except (ValueError, TypeError):
            tracks = []
        if not isinstance(tracks, list):
            tracks = []
        try:
            recipe = json.loads(form.get("recipe") or "null")
        except (ValueError, TypeError):
            recipe = None
        result = {"name": name, "launch_id": form.get('launch_id') or ''}
        mix_card = is_htmx(request) and form.get('mix_card') == '1'
        if getattr(ctx.store, 'activity_paused', False):
            # A save cannot start from a read-only library: a remote playlist
            # would have no durable local owner. Keep the offered mix in place.
            ctx.logger.info('Mix Tape save deferred during storage maintenance')
            if mix_card:
                return JSONResponse({'rejected': True},
                                    headers={'HX-Reswap': 'none', 'X-Mix-Rejected': '1'})
            return Response(headers={'HX-Reswap': 'none'})
        if not tracks:
            result["error"] = "Keep at least one track to create a playlist."
        else:
            try:
                began = time.perf_counter()
                res = activity_for(ctx).wrap('create generated playlist', commands.home,
                    name, tracks, recipe)()
                ctx.logger.info('Mix save timing: local save=%.2fs', time.perf_counter() - began)
                result.update(ytm=res.get("new_ytm"), pid=res["pid"], added=res["added"])
                adopted = None
                launch_key = form.get('launch_id') or ''
                with provisional_lock:
                    waiting = seeding.pop(launch_key, None) if res.get('pid') else None
                if waiting is not None:
                    try:
                        adopted = waiting.result(timeout=4)
                    except Exception:
                        adopted = None
                    with provisional_lock:
                        provisional.pop(launch_key, None)
                if res.get('pid') and adopted:
                    # The first song already plays from this provider playlist.
                    # Adopt it as this save's mirror; the ordinary pass appends
                    # the rest. A mismatch leaves the normal create path.
                    try:
                        activity_for(ctx).run_worker('playlist_mirror', ctx.store.playlists.adopt_provisional_mirror,
                                                     res['pid'], adopted)
                    except Exception:
                        ctx.logger.info('Provisional Mix playlist not adopted', exc_info=True)
                result['destination_url'] = res['playlist_url']
                if res.get('pid'):
                    result['playback_queue'] = music_api(ctx).queue(PlayMusic(kind='playlist', id=res['pid']))
                if result.get('playback_queue'):
                    first = result['playback_queue'][0]
                    seed_playback_id = form.get('seed_playback_id')
                    if first.get('source') == 'youtube' and seed_playback_id:
                        # Provisional creation can exceed the browser's 1.5s race
                        # window, so /play may have arrived after /home/generate.
                        # Resolve the exact retained intent for this seed playback.
                        requested = ctx.background_jobs.requested_playback(
                            seed_playback_id, ctx.bridge.current_playback_intent())
                        playback_intent = requested.intent if requested is not None else intent
                        ctx.background_jobs.playback(res['pid'], first['videoId'], seed_playback_id, playback_intent)
                if form.get('first_sounds') == '1' and res.get('added'):
                    try:
                        ctx.first_sounds.begin(res)
                    except Exception:
                        ctx.logger.exception('could not retain First sounds continuation')
                if res['status'] == 'rejected':
                    result['error'] = 'No songs were added to this playlist.'
            except playlist_generated.TrackLengthLimitError as exc:
                result.update(error=str(exc), track_length_limited=True)
            except ActionInputError as exc:
                ctx.logger.warning('Mix Tape save rejected (%s): %s', exc.code, exc)
                result['error'] = str(exc)
            except Exception:  # noqa: BLE001 - surface a friendly card, log the detail
                ctx.logger.exception("generate playlist %r failed", name)
                result.update(save_uncertain=True, error="We couldn’t confirm that your mix was saved.",
                              selected_tracks=[track for track in tracks if isinstance(track, dict)]
                              if isinstance(tracks, list) else [])
        if mix_card:
            if not result.get('error') and result.get('playback_queue'):
                saved = {'entries': result['playback_queue'], 'playlist_url': result['destination_url'],
                         'added': result['added']}
                if receipt is not None:
                    receipt.result = saved
                return JSONResponse(saved,
                                    headers={'HX-Reswap': 'none', 'X-Mix-Playback': '1'})
            # A Mix Tape offer never becomes a separate result/playback screen.
            return JSONResponse({'rejected': True},
                                headers={'HX-Reswap': 'none', 'X-Mix-Rejected': '1'})
        template = ('_partials/artist_playback.html' if form.get('artist_start') == '1'
                    else '_partials/generated_result.html')
        return templates.TemplateResponse(request, template, result)

    return router

