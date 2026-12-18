"""Home Radio and saved-playlist session endpoints."""
import asyncio
from contextlib import ExitStack
import logging
import time
from typing import Literal

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from yt_playlist.rec import access
from yt_playlist.core.worker_coordinator import INTERACTIVE
from yt_playlist.web.context import Ctx
from yt_playlist.web import artist_links
from yt_playlist.web.artist_links import radio_navigation

logger = logging.getLogger(__name__)


class PlaybackOccurrence(BaseModel):
    episode_id: str = Field(min_length=1, max_length=64)
    occurrence_id: int = Field(gt=0)


class RadioExit(BaseModel):
    reason: Literal['completed', 'skip', 'rating_advance', 'failed', 'unknown', 'interrupted']
    capture: str | None = Field(default=None, max_length=128)
    started: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    audible: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class PreviousOccurrence(BaseModel):
    occurrence_id: int = Field(gt=0)
    exit: RadioExit


class PlaybackRotation(PlaybackOccurrence):
    forward_only: bool = False
    previous: PreviousOccurrence | None = None


class PlaybackContinuation(PlaybackOccurrence):
    exit: RadioExit | None = None
    unplayed: bool = False
    unplayed_reason: str | None = Field(default=None, max_length=200)


class SeedPlayback(BaseModel):
    recording_key: str | None = Field(default=None, min_length=1, max_length=200)
    video_id: str | None = Field(default=None, min_length=1, max_length=200)
    menu_id: str | None = Field(default=None, max_length=200)


async def launch_radio(ctx, data):
    """Run the ordinary On Air launch for UI and local-client requests."""
    commands = Ctx.radio_commands(ctx)

    async def admitted_start(ownership, intent, launch):
        # A submitted launch remains owned while its work drains, including
        # when the requesting client disconnects.
        with ownership:
            prepared = ctx.radio.work.start_worker(commands.start,
                args=(data, intent, launch), worker='radio_launch', priority=INTERACTIVE)
            return await asyncio.wrap_future(prepared)

    with ExitStack() as ownership:
        intent, launch = ownership.enter_context(commands.admit_start(data))
        # Admission and cancellation are live control state, independent of the
        # writer queue. Reject an already cancelled launch here; queuing its
        # rejection behind a newer Start would block the Cancel/Start protocol.
        # All admitted launch work still belongs to the sole coordinator.
        if launch.cancelled.is_set():
            return {'ok': False, 'reason': 'Stopped during start.'}
        if launch.trace and not launch.replay:
            clicked = data['clicked_at_ms']
            if 0 < clicked < 2**53:
                logger.info('Radio launch timing: launch=%r stage=request clicked_at_ms=%d click_to_request_ms=%d',
                            launch.launch_id, clicked, time.time_ns() // 1_000_000 - clicked)
        task = asyncio.create_task(admitted_start(ownership.pop_all(), intent, launch))
        return await asyncio.shield(task)


def present_radio(ctx, state):
    if not state.get('directions'):
        return state
    with ctx.store.read_view() as reader:
        return radio_navigation(state, reader.artists)


def radio_snapshot(ctx):
    from yt_playlist.core.db_context import sql_only_request_read
    with sql_only_request_read():
        ctx.radio.prepare()
        return present_radio(ctx, ctx.radio.state())


def build(ctx):
    router = APIRouter()
    radio = ctx.radio

    async def playback_command(command, *args, sql_only=False, **kwargs):
        # Transport reads/control must not wait for the preparation worker.
        # Transitions and Stop submit only their persistence/repair work there.
        def run():
            from contextlib import nullcontext
            from yt_playlist.core.db_context import RequestRead, sql_only_request_read
            with sql_only_request_read() if sql_only else nullcontext():
                with RequestRead(ctx.store).entered():
                    result = command(*args, **kwargs)
                return present_radio(ctx, result) if isinstance(result, dict) else result
        return await run_in_threadpool(run)

    @router.get("/radio/status")
    def status():
        return radio_snapshot(ctx)

    @router.get('/radio/launch/{launch_id}')
    def launch_status(launch_id: str):
        # Reconcile only the admitted application job. This read cannot start
        # playback, schedule preparation, or wait for extension observations.
        if not 1 <= len(launch_id) <= 64:
            return {'launch_id': launch_id, 'pending': False, 'ok': False, 'unknown': True}
        from yt_playlist.core.db_context import sql_only_request_read
        with sql_only_request_read():
            return present_radio(ctx, radio.launch_result(launch_id))

    @router.get("/radio/seeds")
    def seeds():
        requested_at = time.monotonic()

        result = radio.seeds()
        logger.info('Radio starter grid: elapsed=%.3fs tracks=%d',
                    time.monotonic() - requested_at, len(result['tracks']))
        return result

    @router.post('/radio/continue')
    async def continuation(data: PlaybackContinuation, request: Request):
        logger.info('Radio continuation requested: episode=%s occurrence=%s unplayed=%s reason=%r client=%r',
                    data.episode_id, data.occurrence_id, data.unplayed, data.unplayed_reason,
                    request.headers.get('x-playback-client', 'unreported')[:200])
        return await playback_command(radio.recording_transition, data.episode_id, data.occurrence_id,
                                      advance=True, unplayed=data.unplayed, unplayed_reason=data.unplayed_reason,
                                      ending=data.exit.model_dump() if data.exit else None, sql_only=True)

    @router.post('/radio/rotate')
    async def rotate(data: PlaybackRotation, request: Request):
        # This is the app queue's playing-slot event, not a YouTube command
        # acknowledgement. Initial preparation starts with the launch itself;
        # rotation only advances that existing queue and schedules its refill.
        client_asset = request.headers.get('x-playback-client', 'unreported')[:200]
        templates = getattr(ctx, 'templates', None)
        shell_v = templates.env.globals.get('shell_v') if templates is not None else None
        if shell_v and client_asset != 'unreported' and f'v={shell_v}' not in client_asset:
            logger.info('Radio rotate from retained shell: episode=%s occurrence=%s client=%r current_shell=%s',
                        data.episode_id, data.occurrence_id, client_asset, shell_v)
        else:
            logger.debug('Radio rotate: episode=%s occurrence=%s client=%r',
                         data.episode_id, data.occurrence_id, client_asset)
        ending = (dict(occurrence=data.previous.occurrence_id, **data.previous.exit.model_dump())
                  if data.previous else None)
        return await playback_command(radio.rotate_recording, data.episode_id, data.occurrence_id,
                                      forward_only=data.forward_only, ending=ending, sql_only=True)

    @router.get("/radio/playlist")
    def playlist(request: Request):
        state = radio.state()
        tracks = radio.history_tracks(state)
        artist_links.preload(request, ctx.store.artists, tracks=tracks)
        return ctx.templates.TemplateResponse(request, "_partials/radio_playlist.html", {
            "session": state, "tracks": tracks,
        })

    @router.post('/radio/resume')
    async def resume(data: dict = Body(...)):
        if type(data.get('playlist_id')) is int and type(data.get('position')) is int:
            if not isinstance(data.get('episode_id'), str):
                return {'ok': False}
            return await playback_command(radio.recording_resume, data['playlist_id'], data['episode_id'],
                                          data['position'], sql_only=True)
        return {'ok': False}

    @router.post("/radio/start")
    async def start(request: Request):
        try:
            data = await request.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            return {"ok": False, "reason": "Choose a library song to start radio."}
        if any(data.get(key) is not None and not isinstance(data[key], str)
               for key in ("video_id", "recording_key", "local_date", "menu_id", "launch_id", "seed_playback_id")):
            return {"ok": False, "reason": "Invalid Radio Session request."}
        if data.get('launch_id') is not None and not 1 <= len(data['launch_id']) <= 64:
            return {"ok": False, "reason": "Invalid Radio Session request."}
        if data.get('seed_playback_id') is not None and not 1 <= len(data['seed_playback_id']) <= 64:
            return {"ok": False, "reason": "Invalid Radio Session request."}
        seed_playlist = data.get('seed_playlist_id')
        if seed_playlist is not None and (type(seed_playlist) is not int or not 0 < seed_playlist < 2**63):
            return {"ok": False, "reason": "Invalid Radio Session request."}
        playlist_id = data.get("playlist_id")
        if playlist_id is not None and (type(playlist_id) is not int or not 0 < playlist_id < 2**63
                                        or data.get("video_id") or data.get('recording_key')):
            return {"ok": False, "reason": "Choose a playlist to start radio."}
        try:
            state = await launch_radio(ctx, data)
            # Rendering uses readers, never a turn on the writer coordinator.
            return await run_in_threadpool(present_radio, ctx, state)
        except access.AccessDenied as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            logger.warning('Radio start rejected', exc_info=True)
            return {"ok": False, "reason": str(exc)}

    @router.post('/radio/seed')
    async def seed(data: SeedPlayback):
        # Dispatch this recording, then start preparation independently. No
        # output/playing acknowledgement gates the application launch job.
        # Session saving, version scans and mirror work stay in its worker.
        try:
            return await playback_command(Ctx.radio_commands(ctx).seed, data.model_dump())
        except access.AccessDenied as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError:
            return {'ok': False, 'refresh_seeds': True}

    @router.post("/radio/stop")
    async def stop(data: dict | None = Body(None)):
        launch_id = (data or {}).get('launch_id')
        episode_id = (data or {}).get('episode_id')
        if launch_id is not None and (not isinstance(launch_id, str) or not 1 <= len(launch_id) <= 64):
            return {'ok': False}
        if episode_id is not None and (not isinstance(episode_id, str) or not 1 <= len(episode_id) <= 64):
            return {'ok': False}
        ending = None
        if episode_id and data.get('exit') and type(data.get('occurrence_id')) is int:
            try:
                ending = dict(occurrence=data['occurrence_id'], **RadioExit.model_validate(data['exit']).model_dump())
            except ValueError:
                return {'ok': False}
        return await playback_command(radio.stop, launch_id=launch_id, episode_id=episode_id,
                                      ending=ending, sql_only=True)

    @router.post("/radio/select")
    async def select(request: Request):
        try:
            data = await request.json()
            if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("proposal_id", "menu_id")):
                raise ValueError("Choose one of the current radio directions.")
            video_id = data.get('video_id')
            recording_key = data.get('recording_key')
            if recording_key is not None and (not isinstance(recording_key, str) or not recording_key.strip()):
                raise ValueError('Choose a current song from the stream.')
            if 'video_id' in data and (not isinstance(video_id, str) or not video_id.strip()):
                raise ValueError("Choose a current song from the stream.")
            serial, intent = Ctx.radio_commands(ctx).admit_select(recording_key or video_id)
            return await playback_command(radio.select, data["proposal_id"], data["menu_id"], video_id,
                                          recording_key=recording_key, serial=serial, intent=intent,
                                          sql_only=True)
        except ValueError as exc:
            return {"ok": False, "reason": str(exc)}

    @router.post("/radio/tune")
    async def tune(request: Request):
        try:
            commands = Ctx.radio_commands(ctx)
            values, serial = commands.admit_tuning(await request.json())
        except (ValueError, TypeError):
            logger.info("Radio tuning refused: reason=invalid_controls")
            return {"ok": False, "tune_reason": "invalid_controls"}
        logger.info("Radio tuning requested: serial=%d values=%s client=%r", serial, values,
                    request.headers.get('x-radio-tuning-client', 'unknown')[:64])

        # Candidate preparation may load the model. Only the resulting control
        # change and saved-tail edit return to the frontend writer.
        prepared = radio.work.start_worker(commands.tune,
            args=(values, serial), worker='radio_tuning', priority=INTERACTIVE)
        state = await asyncio.shield(asyncio.wrap_future(prepared))
        return await run_in_threadpool(present_radio, ctx, state)

    @router.post("/radio/seen")
    async def seen(request: Request):
        try:
            data = await request.json()
            if not isinstance(data, dict) or not isinstance(data.get("menu_id"), str):
                return {"ok": False}
            return await playback_command(radio.seen, data["menu_id"], sql_only=True)
        except ValueError:
            return {"ok": False}

    return router
