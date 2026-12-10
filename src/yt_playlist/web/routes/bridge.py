"""Extension transport, browser-origin authentication, and playback HTTP endpoints.

The browser stamps extension origins; web pages cannot forge them. Observations
update presentation and listening history without scheduling playlist work.
"""
import asyncio
import json
import logging
import re
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from anyio import CancelScope
from contextlib import nullcontext
from fastapi import APIRouter, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field
from starlette.websockets import WebSocketState
from starlette.concurrency import run_in_threadpool

from yt_playlist.core.activity import activity_for
from yt_playlist.core.db_context import RequestRead, sql_only_request_read
from yt_playlist.controllers.playback_observations import player_snapshot as _now_playing_snapshot
from yt_playlist.web.context import Ctx

logger = logging.getLogger(__name__)
EXTENSION_ID = "opmmbolbdgdkphfocffpjpgmelkkjkcn"  # Chrome Web Store build
DEV_EXTENSION_ID = "edhplcadobipneepllhkkajckoammpnk"  # unpacked extension/ manifest key
EXTENSION_ORIGIN = f"chrome-extension://{EXTENSION_ID}"
EXTENSION_ORIGINS = {EXTENSION_ORIGIN, f"chrome-extension://{DEV_EXTENSION_ID}"}


class PlaylistPlayingSlot(BaseModel):
    """Application queue identity, deliberately without provider observations."""
    model_config = ConfigDict(extra='forbid')
    playlist_id: int = Field(strict=True, gt=0)
    occurrence_id: int = Field(strict=True, gt=0)


def _capture_diagnostics(value):
    """Retain bounded sensor structure, never arbitrary page data or song/account values."""
    if not isinstance(value, dict):
        return None
    result = {key: item if type(item := value.get(key)) is bool else None for key in (
        "hasVideo", "accountKnown", "metadataVerified", "paused", "muted", "barHasVideo",
        "barMatchesVideo", "ratingMatchesVideo", "barHasTitle", "barHasArtist",
        "barTitleMatches", "barArtistMatches")}
    for key in ("barCandidates", "ratingCandidates"):
        count = value.get(key)
        result[key] = count if type(count) is int and 0 <= count <= 32 else None
    sources = value.get("sources")
    result["sources"] = []
    if isinstance(sources, list):
        allowed = {root + suffix for root in ("bar", "rating")
                   for suffix in (".data", ".polymerController.data", ".__data.data")}
        for source in sources[:6]:
            if (not isinstance(source, dict) or not isinstance(source.get("source"), str)
                    or source["source"] not in allowed):
                continue
            item = {"source": source["source"], "present": source.get("present") is True}
            for key in ("keys", "targetKeys"):
                keys = source.get(key)
                item[key] = [field[:32] for field in keys[:8] if isinstance(field, str)] \
                    if isinstance(keys, list) else []
            result["sources"].append(item)
    return result


def _record_connection(ctx):
    # Compatibility hook for independently assembled transports. The command
    # owns persistence, and the socket never waits here before receiving replies.
    return Ctx.bridge_connection(ctx).record()


def build(ctx, *, observations=None) -> APIRouter:
    router = APIRouter()
    bridge = ctx.bridge
    if observations is None:
        observations = Ctx.bridge_observations(ctx, connected=lambda: _record_connection(ctx))
    # Drain the previous socket's admitted observations before replacement.
    # Transport lifecycle never owns the application's playlist/session.
    lifecycle_lock = asyncio.Lock()

    @router.get("/bridge/status")
    def bridge_status(response: Response):
        live = getattr(ctx, 'live_events', None)
        if live is not None:
            response.headers['X-Live-Version'] = str(live.version('playback'))
        if getattr(ctx, 'store', None) is None:
            return Ctx.playback_commands(ctx, monotonic=time.monotonic).status()
        with sql_only_request_read(), ctx.store.read_view() as reader:
            commands = Ctx.playback_commands(ctx, monotonic=time.monotonic, reader=reader)
            return commands.status(reader=reader)

    @router.post("/play")
    async def play(request: Request):
        try:
            payload = await request.json()
            url = payload.get("url") or ""
        except Exception:
            url = ""
        if not url.startswith("https://music.youtube.com/"):
            return {"ok": False, "error": "url must be a music.youtube.com link"}
        playback_id = payload.get('playbackId')
        if playback_id is not None and (not isinstance(playback_id, str)
                                       or re.fullmatch(r'[0-9a-f]{32}', playback_id) is None):
            return {'ok': False}
        # An app-generated occurrence token is known before HTTP dispatch.
        # Launch preparation can therefore start after source handoff without
        # waiting for this request's receipt or querying provider output.
        if payload.get('mixed') is True:
            playback_id = playback_id or uuid4().hex
        else:
            playback_id = None
        client_asset = request.headers.get('x-playback-client', 'unreported')[:200]
        templates = getattr(ctx, 'templates', None)
        shell_v = templates.env.globals.get('shell_v') if templates is not None else None
        if shell_v and client_asset != 'unreported' and f'v={shell_v}' not in client_asset:
            logger.info('Playback dispatch from retained shell: client=%r current_shell=%s', client_asset, shell_v)
        else:
            logger.debug('Playback dispatch: client=%r', client_asset)
        commands = Ctx.playback_commands(ctx)
        intent = commands.admit(url, playback_id=playback_id, playlist_id=payload.get('playlistId'))
        def dispatch():
            store = getattr(ctx, 'store', None)
            with (sql_only_request_read() if store is not None else nullcontext()), (
                    RequestRead(store).entered() if store is not None else nullcontext()):
                # A prepared occurrence needs only a read and a player command.
                # Never put its audio behind recommendation preparation.
                return commands.play(url, intent,
                    continuation=payload.get('continuation') is True,
                    generated=payload.get('generated') is True,
                    playback_id=playback_id,
                    playlist_id=payload.get('playlistId'), occurrence_id=payload.get('occurrenceId'),
                    album_id=payload.get('albumId'),
                    radio_launch_id=payload.get('radioLaunchId'))
        return await run_in_threadpool(dispatch)

    @router.post('/playlists/playing-slot')
    async def playlist_playing_slot(data: PlaylistPlayingSlot):
        # The ordinary queue adapter owns this app event, including local
        # playback. It only admits a reader task for the retained First Sounds
        # playlist; the worker validates the saved occurrence and tail again.
        first_sounds = getattr(ctx, 'first_sounds', None)
        return {'ok': first_sounds is not None and first_sounds.played(data.playlist_id, data.occurrence_id)}

    @router.get("/bridge/track-end")
    def track_end():
        if hasattr(bridge, 'player_snapshot'):
            playing, seen, retained, retained_at = bridge.player_snapshot()
        else:
            playing, seen = bridge.now_playing, bridge.now_playing_seen_at
            retained, retained_at = bridge.resumable_player, bridge.resumable_player_seen_at
        if playing and (seen is None or time.monotonic() - seen > 8):
            playing = None
        if not playing:
            if (bridge.connected and retained and retained.get('paused') and retained.get('ended') is True
                    and retained.get('playback_id') and retained_at is not None
                    and time.monotonic() - retained_at < 300):
                playing, seen = retained, retained_at
        fields = ("video_id", "playback_id", "paused", "position", "muted", "tab_muted", "output_ready", "ended",
                  "resume_unverified", "playlist_ytm_id", "playback_failure")
        sample = {field: playing.get(field) for field in fields} if playing else None
        if sample is not None:
            with sql_only_request_read():
                commands = Ctx.playback_commands(ctx)
                native_entry = commands.native_playlist_entry(playing)
                if native_entry is not None:
                    sample['queue_entry'] = native_entry
                album_entry = commands.native_album_entry(playing)
                if album_entry is not None:
                    sample['album_entry'] = album_entry
        return {"connected": bridge.connected, "last_end": bridge.last_track_end,
                "uncertain_end": bridge.last_uncertain_end, "seen_at": seen,
                "playing": sample}

    @router.post("/now-playing/rate")
    async def now_playing_rate(request: Request):
        try:
            data = await request.json()
            action, video_id = data.get("action"), data.get("videoId")
            like_status = data.get("likeStatus")
            advance = data.get('advance', True)
        except Exception:
            action = video_id = None
            like_status = None
            advance = True
        if action not in ("like", "dislike"):
            return {"ok": False}
        if not isinstance(video_id, str) or not video_id:
            return {"ok": False}
        if like_status is not None and like_status not in ("LIKE", "DISLIKE", "INDIFFERENT"):
            return {"ok": False}
        if not isinstance(advance, bool):
            return {'ok': False}
        try:
            commands = Ctx.playback_commands(ctx)

            def requested_rating():
                recording = ctx.store.tracks.recording_for_source(video_id)
                status = like_status
                if recording is not None and status is None:
                    want = 'LIKE' if action == 'like' else 'DISLIKE'
                    current = ctx.store.tracks.recording_rating_status(recording)
                    status = 'INDIFFERENT' if current == want else want
                return recording, status

            # Resolve the displayed state through this request's independent
            # reader. Only the subsequent mutation belongs on the coordinator.
            recording, like_status = await run_in_threadpool(requested_rating)
            if recording is not None:
                result = await commands.rate_recording(
                    recording, like_status, advance=advance)
            else:
                result = await commands.rate(action, video_id, like_status, advance=advance)
            if not result.get('ok'):
                return {'ok': False}
        except Exception:
            logger.warning("rating failed: video=%s desired=%s", video_id, like_status, exc_info=True)
            return {"ok": False}
        return result

    @router.post("/now-playing/next")
    async def now_playing_next(request: Request):
        video_id = None
        try:
            video_id = (await request.json()).get("videoId")
            if not isinstance(video_id, str) or not video_id:
                return {"ok": False, "error": "displayed video ID is required"}
            result = await Ctx.playback_commands(ctx).skip(video_id)
            if not result.get("ok"):
                logger.warning("skip dispatch failed: video=%s reason=%s", video_id, result.get("error"))
            return result
        except Exception:
            logger.warning("skip failed: video=%s", video_id, exc_info=True)
            return {"ok": False}

    @router.post('/now-playing/seek')
    async def now_playing_seek(videoId: str, position: float):
        return await Ctx.playback_commands(ctx).seek(videoId, position)

    @router.post("/now-playing/toggle")
    async def now_playing_toggle(action: str = "toggle", resume: bool = False, videoId: str = "",
                                 playlist: str | None = None, queueIndex: int | None = None):
        return await Ctx.playback_commands(ctx, monotonic=time.monotonic).toggle(
            action, resume, videoId, playlist=playlist, queue_index=queueIndex)

    @router.websocket("/bridge/ws")
    async def bridge_ws(ws: WebSocket):
        if ws.headers.get("origin") not in EXTENSION_ORIGINS:
            logger.warning("bridge handshake rejected (origin %r)", ws.headers.get("origin"))
            await ws.close(code=1008)
            return
        await ws.accept()
        loop = asyncio.get_running_loop()
        send_lock = asyncio.Lock()
        send_failed = asyncio.Event()
        radio_launch = None
        radio_playing = False

        async def send(frame):
            nonlocal radio_launch, radio_playing
            async with send_lock:
                launch_id = frame.get('radioLaunchId')
                sent_at = time.time_ns() // 1_000_000 if launch_id else None
                try:
                    await ws.send_json(frame)
                except Exception:
                    send_failed.set()
                    raise
                if frame.get('type') == 'navigate':
                    radio_launch = None
                    radio_playing = False
                    if launch_id:
                        query = parse_qs(urlsplit(frame['url']).query)
                        if query.get('v') and query.get('list'):
                            video, playlist = query['v'][0], query['list'][0]
                            radio_launch = (launch_id, video, playlist, sent_at)
                            logger.info('Radio launch timing: launch=%r stage=websocket_sent at_ms=%d playlist=%s video=%s',
                                        launch_id, sent_at, playlist, video)

        async def receive():
            frame = asyncio.create_task(ws.receive_json())
            lost = asyncio.create_task(send_failed.wait())
            try:
                done, _ = await asyncio.wait({frame, lost}, return_when=asyncio.FIRST_COMPLETED)
                if lost in done:
                    raise WebSocketDisconnect()
                return frame.result()
            finally:
                frame.cancel()
                lost.cancel()
                # Preserve the original scope cancellation while joining both
                # children; another cancellation at gather can replace it with
                # an unscoped CancelledError and leak through ASGI shutdown.
                with CancelScope(shield=True):
                    await asyncio.gather(frame, lost, return_exceptions=True)

        async def keepalive():
            # MV3 service workers otherwise sleep after about 30 seconds without messages.
            try:
                while True:
                    await asyncio.sleep(20)
                    await send({"ping": 1})
            except Exception:
                pass

        async with lifecycle_lock:
            conn_id = bridge.connect(send, loop)
        ping_task = asyncio.create_task(keepalive())
        store = getattr(ctx, "store", None)
        last_duration = None
        try:
            observations.connection()
            logger.info("extension bridge connected")
            # A concurrent command/keepalive can fail while pairing or play
            # persistence runs off-thread. Starlette then marks the socket
            # disconnected before receive_json can observe a disconnect frame.
            while ws.application_state == WebSocketState.CONNECTED:
                msg = await receive()
                # No await separates this check from presence updates or reply
                # resolution. Only this event loop installs socket owners.
                if bridge.connection_id != conn_id:
                    break
                if not isinstance(msg, dict):
                    logger.warning("malformed bridge frame, ignoring: %r", msg)
                    continue
                kind = msg.get("type")
                if kind == 'radio-launch-timing':
                    if radio_launch and msg.get('launchId') == radio_launch[0] and msg.get('method') in (
                            'loaded-tab', 'tab-update', 'new-tab', 'failed'):
                        stamps = [msg.get(key) for key in ('receivedAt', 'admittedAt', 'selectedAt', 'dispatchedAt')]
                        if all(type(stamp) is int and 0 < stamp < 2**53 for stamp in stamps[:3]) and (
                                stamps[3] is None or type(stamps[3]) is int and 0 < stamps[3] < 2**53):
                            logger.info('Radio launch timing: launch=%r stage=browser method=%s '
                                        'received_at_ms=%s lock_at_ms=%s tab_at_ms=%s dispatch_returned_at_ms=%s',
                                        radio_launch[0], msg['method'], *stamps)
                    continue
                if kind == 'queue-report':
                    # Log-only extension diagnostic. No application decision,
                    # retry or completion reads this.
                    logger.info('Extension queue report: %s', {key: (str(value)[:200] if not isinstance(value, bool) else value)
                        for key, value in msg.items() if key != 'type'})
                    continue
                if kind == 'radio-launch-recovery':
                    action = msg.get('action')
                    if radio_launch and msg.get('launchId') == radio_launch[0] and action in (
                            'confirmed-native', 'confirmed-heartbeat', 'navigate', 'activate'):
                        version = msg.get('extensionVersion')
                        if not isinstance(version, str) or not re.fullmatch(r'[0-9]{1,5}(?:\.[0-9]{1,5}){0,3}', version):
                            version = 'unknown'
                        logger.info('Radio launch timing: launch=%r stage=recovery action=%s extension_version=%s',
                                    radio_launch[0], action, version)
                    continue
                if kind == 'pevent' and msg.get('kind') == 'native-playing':
                    player_playlist, video_id = msg.get('playlist'), msg.get('videoId')
                    at, source = msg.get('playingAt'), msg.get('playingSource')
                    now_ms = time.time_ns() // 1_000_000
                    confirmed = (isinstance(video_id, str) and isinstance(player_playlist, str)
                                 and type(at) is int and 0 < at <= now_ms
                                 and source in ('media-event', 'media-sample')
                                 and not (msg.get('paused') or msg.get('muted') or msg.get('volume') == 0))
                    if radio_launch and not radio_playing:
                        launch_id, video, playlist, sent_at = radio_launch
                        if (confirmed and video_id == video and player_playlist.removeprefix('RDAMPL') == playlist
                                and sent_at <= at):
                            logger.info('Radio launch timing: launch=%r stage=playing at_ms=%d websocket_to_playing_ms=%d '
                                        'player_to_server_ms=%d source=%s', launch_id, at, at - sent_at, now_ms - at, source)
                            radio_playing = True
                    if (store is not None and confirmed and msg.get('activePlayback') is True
                            and msg.get('brandKnown') is True and isinstance(msg.get('brandId', ''), str)
                            and re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id) and player_playlist):
                        try:
                            await run_in_threadpool(observations.receive, 'live', {
                                'videoId': video_id, 'playlist': player_playlist,
                                'brandId': msg.get('brandId', ''), 'brandKnown': True, 'videoVerified': True,
                                'metadataVerified': False,
                                'nativeRadioStart': msg.get('newQueueStart') is not True,
                                'newQueueStart': msg.get('newQueueStart') is True,
                                'listeningId': msg.get('listeningId'),
                                'timeZone': msg.get('timeZone')},
                                getattr(ctx, 'now_fn', time.time)())
                        except Exception:
                            logger.warning('failed to persist native Radio start', exc_info=True)
                    continue
                if kind == "sensor-health":
                    try:
                        counts = {key: max(0, int(msg.get(field) or 0)) for key, field in (
                            ("ytm_tabs", "ytmTabs"), ("responding_tabs", "respondingTabs"),
                            ("reinjected_tabs", "reinjectedTabs"), ("reloaded_tabs", "reloadedTabs"))}
                    except (TypeError, ValueError):
                        logger.warning("malformed sensor-health frame, ignoring: %r", msg)
                        continue
                    health = {**counts, "healthy": bool(msg.get("healthy")),
                        "recovering": bool(msg.get("recovering")), "error": str(msg.get("error") or "")[:500]}
                    versions = msg.get("versions")
                    if isinstance(versions, list):
                        health["versions"] = [
                            {"ok": bool(item.get("ok")), **{
                                key: value if type(value := item.get(key)) is int and 0 <= value < 2**53 else None
                                for key in ("tabId", "receiverRevision", "mainVersion", "mainRevision", "mainAgeMs")},
                             "capture": _capture_diagnostics(item.get("capture"))}
                            for item in versions[:8] if isinstance(item, dict)]
                    bridge.update_sensor_health(health, clear_resumable=counts["ytm_tabs"] == 0)
                    continue
                if kind == "player-closed":
                    bridge.clear_players()
                    continue
                if kind == "now-heartbeat":
                    snapshot = None
                    if msg.get("videoId") or msg.get("title"):
                        previous, *_ = bridge.player_snapshot()
                        snapshot = bridge.observe_player(
                            _now_playing_snapshot(msg, previous), seen_at=time.monotonic())
                    else:
                        bridge.touch_now_playing(seen_at=time.monotonic())
                    if snapshot is not None:
                        if snapshot.get('duration_verified') and store is not None:
                            duration_key = (snapshot.get('video_id') or msg.get('videoId'), snapshot.get('duration'))
                            if duration_key != last_duration:
                                last_duration = duration_key
                                await run_in_threadpool(observations.receive, 'duration', msg,
                                                        getattr(ctx, 'now_fn', time.time)())
                    continue
                if kind == "play":
                    bridge.observe_player(_now_playing_snapshot(msg), seen_at=time.monotonic())
                    if (msg.get("paused") or msg.get("muted") or msg.get("tabMuted")
                            or msg.get("volume") == 0):
                        continue
                    now = getattr(ctx, "now_fn", time.time)()
                    if store is not None:
                        try:
                            await run_in_threadpool(observations.receive, 'live', msg, now)
                        except Exception:
                            logger.warning("failed to persist play event", exc_info=True)
                    continue
                if kind == "playback_ended":
                    video_id = msg.get("videoId")
                    playback_id = msg.get("playbackId")
                    playlist = msg.get("playlist") if isinstance(msg.get("playlist"), str) else ""
                    brand_id = msg.get("brandId") if isinstance(msg.get("brandId"), str) else ""
                    brand_known = msg.get("brandKnown") is True
                    output_ended = msg.get("outputEnded") is True
                    if isinstance(video_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", video_id):
                        if output_ended and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                            bridge.track_ended(video_id, playback_id)
                        radio = getattr(ctx, "radio", None)
                        if radio is not None and hasattr(radio, "handle_playback_ended"):
                            try:
                                await run_in_threadpool(
                                    radio.handle_playback_ended,
                                    video_id=video_id,
                                    playlist=playlist,
                                    playback_id=playback_id,
                                    brand_id=brand_id,
                                    brand_known=brand_known,
                                )
                            except Exception:
                                logger.warning("failed to handle playback_ended", exc_info=True)
                    continue
                if kind == "pevent":
                    now = getattr(ctx, "now_fn", time.time)()
                    if msg.get("kind") == "mixed-ended":
                        video_id, playback_id = msg.get("videoId"), msg.get("playbackId")
                        if isinstance(video_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                            bridge.track_ended(video_id, playback_id)
                        continue
                    if msg.get('kind') == 'ended' and msg.get('outputEnded') is True:
                        video_id = msg.get('videoId')
                        if isinstance(video_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
                            bridge.track_ended(video_id, msg.get('playbackId'))
                    if msg.get("kind") == "state":
                        bridge.update_player_state(
                            msg.get("playbackId"), msg.get("videoId"),
                            paused=msg.get("state") == "paused",
                            ended=(msg["ended"] is True) if "ended" in msg else None,
                            seen_at=time.monotonic(),
                        )
                    elif msg.get("kind") == "bye":
                        bridge.bye_player(msg.get("playbackId"))
                    if store is not None:
                        try:
                            await run_in_threadpool(observations.receive, 'player', msg, now)
                        except Exception:
                            logger.warning("failed to persist player event", exc_info=True)
                    continue
                try:
                    req_id, status, body = int(msg["id"]), int(msg["status"]), msg["body"]
                except (KeyError, ValueError, TypeError):
                    logger.warning("malformed bridge frame, ignoring: %r", msg)
                    continue
                bridge.resolve(req_id, status, body, source_timezone=msg.get("timeZone"),
                               response_headers=msg.get("headers"))
        except WebSocketDisconnect:
            pass
        finally:
            ping_task.cancel()
            # Socket cancellation must not skip its admitted observations.
            with CancelScope(shield=True):
                await asyncio.gather(ping_task, return_exceptions=True)
                async with lifecycle_lock:
                    if bridge.disconnect(conn_id):
                        try:
                            await run_in_threadpool(observations.retire)
                        except Exception:
                            logger.warning("failed to drain bridge observations on disconnect", exc_info=True)
                        logger.info("extension bridge disconnected")

    return router
