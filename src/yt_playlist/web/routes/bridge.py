"""Extension transport, browser-origin authentication, and playback HTTP endpoints.

The browser stamps extension origins; web pages cannot forge them. Observations
update presentation and listening history without scheduling playlist work.
"""
import asyncio
import logging
import re
import time
from typing import Annotated
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from anyio import CancelScope
from contextlib import nullcontext
from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from starlette.websockets import WebSocketState
from starlette.concurrency import run_in_threadpool

from yt_playlist.core import file_paths, playback_curves
from yt_playlist.composition.music_api_composition import music_api
from yt_playlist.core.db_context import RequestRead, sql_only_request_read
from yt_playlist.controllers.playback_observations import player_snapshot as _now_playing_snapshot
from yt_playlist.web.context import Ctx

logger = logging.getLogger(__name__)
EXTENSION_ID = "opmmbolbdgdkphfocffpjpgmelkkjkcn"  # Chrome Web Store build
DEV_EXTENSION_ID = "edhplcadobipneepllhkkajckoammpnk"  # unpacked extension/ manifest key
EXTENSION_ORIGIN = f"chrome-extension://{EXTENSION_ID}"
EXTENSION_ORIGINS = {EXTENSION_ORIGIN, f"chrome-extension://{DEV_EXTENSION_ID}"}

_Amplitude = Annotated[float, Field(strict=True, ge=0, le=1)]
_Bucket = Annotated[int, Field(strict=True, ge=0)]
_Levels = Annotated[list[tuple[_Bucket, _Amplitude, _Amplitude]], Field(min_length=1, max_length=64)]
_Recording = Annotated[int, Field(strict=True, gt=0, lt=2**63)]
_CurveVideo = Annotated[str, Field(pattern=r'^video:[a-zA-Z0-9_-]{1,128}$')]
_level_adapter = TypeAdapter(_Levels)


def _curve_root(store):
    return file_paths.root_for_database(store._db_path, store._evidence_key, 'playback-curves')


def record_levels(ctx, source, play_id, bucket_count, levels):
    if not isinstance(source, str) or not 0 < len(source) <= 256:
        return
    if not isinstance(play_id, str) or not 0 < len(play_id) <= 128:
        return
    if type(bucket_count) is not int or not 1 <= bucket_count <= playback_curves.MAX_BUCKETS:
        return
    try:
        levels = _level_adapter.validate_python(levels)
    except ValidationError:
        return
    if any(index >= bucket_count or power > peak * peak + 1e-9 for index, power, peak in levels):
        return
    store = ctx.store
    if store.activity_paused:
        return
    with sql_only_request_read(), store.read_view() as reader:
        recording = reader.tracks.recording_for_source(source)
    if recording:
        measured, base = playback_curves.add_levels(
            _curve_root(store), recording, levels, bucket_count=bucket_count)
        if live := getattr(ctx, 'live_events', None):
            live.playback_levels(recording, play_id, bucket_count, measured, base)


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


def playback_snapshot(ctx, *, monotonic):
    if getattr(ctx, 'store', None) is None:
        return Ctx.playback_commands(ctx, monotonic=monotonic).status()
    with sql_only_request_read(), ctx.store.read_view() as reader:
        commands = Ctx.playback_commands(ctx, monotonic=monotonic, reader=reader)
        return commands.status(reader=reader)


def build(ctx, *, observations=None) -> APIRouter:
    router = APIRouter()
    if observations is None:
        observations = Ctx.bridge_observations(ctx, connected=lambda: _record_connection(ctx))
    # Drain the previous socket's admitted observations before replacement.
    # Transport lifecycle never owns the application's playlist/session.
    playback = PlaybackHTTP(ctx)
    endpoint = BridgeEndpoint(ctx, observations)
    router.get("/bridge/status")(playback.bridge_status)
    router.post("/play")(playback.play)
    router.post("/playlists/playing-slot")(playback.playlist_playing_slot)
    router.post("/now-playing/rate")(playback.now_playing_rate)
    router.post("/now-playing/next")(playback.now_playing_next)
    router.post("/now-playing/seek")(playback.now_playing_seek)
    router.post("/now-playing/toggle")(playback.now_playing_toggle)

    @router.post('/playback/curves')
    def track_curves(recordings: Annotated[list[_Recording | _CurveVideo], Field(max_length=64)]):
        # Resolve videos and earlier recording IDs in one snapshot. Release
        # SQLite before reading the per-recording files.
        videos = [ref[6:] for ref in recordings if isinstance(ref, str)]
        ids = {ref for ref in recordings if isinstance(ref, int)}
        with sql_only_request_read(), ctx.store.read_view() as reader:
            repository = music_api(ctx, store=reader).repository
            _, known = repository.recording_references((), videos)
            ids.update(known.values())
            origins = repository.recording_curve_origins(ids)
        return {'videos': known, 'curves': playback_curves.measured_curves(_curve_root(ctx.store), ids, origins)}

    router.websocket("/bridge/ws")(endpoint.bridge_ws)
    return router


class PlaybackHTTP:
    def __init__(self, ctx):
        self.ctx = ctx

    def bridge_status(self):
        return playback_snapshot(self.ctx, monotonic=time.monotonic)

    async def play(self, request: Request):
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
        templates = getattr(self.ctx, 'templates', None)
        shell_v = templates.env.globals.get('shell_v') if templates is not None else None
        if shell_v and client_asset != 'unreported' and f'v={shell_v}' not in client_asset:
            logger.info('Playback dispatch from retained shell: client=%r current_shell=%s', client_asset, shell_v)
        else:
            logger.debug('Playback dispatch: client=%r', client_asset)
        commands = Ctx.playback_commands(self.ctx)
        intent = commands.admit(url, playback_id=playback_id, playlist_id=payload.get('playlistId'))
        return await run_in_threadpool(self.dispatch, commands, url, intent, playback_id, payload)

    def dispatch(self, commands, url, intent, playback_id, payload):
        store = getattr(self.ctx, 'store', None)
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

    async def playlist_playing_slot(self, data: PlaylistPlayingSlot):
        # The ordinary queue adapter owns this app event, including local
        # playback. It only admits a reader task for the retained First Sounds
        # playlist; the worker validates the saved occurrence and tail again.
        first_sounds = getattr(self.ctx, 'first_sounds', None)
        return {'ok': first_sounds is not None and first_sounds.played(data.playlist_id, data.occurrence_id)}

    def requested_rating(self, video_id, status, action):
        tracks = self.ctx.store.tracks
        recording = tracks.recording_for_source(video_id)
        if recording is not None and status is None:
            want = 'LIKE' if action == 'like' else 'DISLIKE'
            current = tracks.recording_rating_status(recording)
            status = 'INDIFFERENT' if current == want else want
        return recording, status

    async def now_playing_rate(self, request: Request):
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
        brand = data.get('playerBrand')
        if brand is not None and (not isinstance(brand, str) or len(brand) > 128):
            return {'ok': False}
        target = (video_id, brand) if brand is not None else None
        try:
            commands = Ctx.playback_commands(self.ctx)

            # Resolve the displayed state through this request's independent
            # reader. Only the subsequent mutation belongs on the coordinator.
            recording, like_status = await run_in_threadpool(
                self.requested_rating, video_id, like_status, action)
            if recording is not None:
                result = await commands.rate_recording(
                    recording, like_status, advance=advance, player_target=target)
            else:
                result = await commands.rate(action, video_id, like_status, advance=advance, player_target=target)
            if not result.get('ok'):
                return {'ok': False}
        except Exception:
            logger.warning("rating failed: video=%s desired=%s", video_id, like_status, exc_info=True)
            return {"ok": False}
        return result

    async def now_playing_next(self, request: Request):
        video_id = None
        try:
            body = await request.json()
            video_id = body.get("videoId")
            if not isinstance(video_id, str) or not video_id:
                return {"ok": False, "error": "displayed video ID is required"}
            result = await Ctx.playback_commands(self.ctx).controls.skip(video_id, rating_advance=body.get('ratingAdvance') is True)
            if not result.get("ok"):
                logger.warning("skip dispatch failed: video=%s reason=%s", video_id, result.get("error"))
            return result
        except Exception:
            logger.warning("skip failed: video=%s", video_id, exc_info=True)
            return {"ok": False}

    async def now_playing_seek(self, videoId: str, position: float):
        return await Ctx.playback_commands(self.ctx).controls.seek(videoId, position)

    async def now_playing_toggle(self, action: str = "toggle", resume: bool = False, videoId: str = "",
                                 playlist: str | None = None, queueIndex: int | None = None):
        return await Ctx.playback_commands(self.ctx, monotonic=time.monotonic).controls.toggle(
            action, resume, videoId, playlist=playlist, queue_index=queueIndex)


class BridgeEndpoint:
    def __init__(self, ctx, observations):
        self.ctx, self.observations = ctx, observations
        self.lifecycle_lock = asyncio.Lock()

    async def bridge_ws(self, ws: WebSocket):
        if ws.headers.get("origin") not in EXTENSION_ORIGINS:
            logger.warning("bridge handshake rejected (origin %r)", ws.headers.get("origin"))
            await ws.close(code=1008)
            return
        await ws.accept()
        socket = BridgeSocket(ws, self.ctx, self.observations)
        await socket.serve(self.lifecycle_lock)


class BridgeSocket:
    def __init__(self, ws, ctx, observations):
        self.ws = ws
        self.bridge = ctx.bridge
        self.observations = observations
        self.messages = BridgeMessages(ctx, observations)
        self.send_lock = asyncio.Lock()
        self.send_failed = asyncio.Event()

    async def send(self, frame):
        async with self.send_lock:
            launch_id = frame.get('radioLaunchId')
            sent_at = time.time_ns() // 1_000_000 if launch_id else None
            try:
                await self.ws.send_json(frame)
            except Exception:
                self.send_failed.set()
                raise
            if frame.get('type') == 'navigate':
                self.messages.radio_launch = None
                self.messages.radio_playing = False
                if launch_id:
                    query = parse_qs(urlsplit(frame['url']).query)
                    if query.get('v') and query.get('list'):
                        video, playlist = query['v'][0], query['list'][0]
                        self.messages.radio_launch = (launch_id, video, playlist, sent_at)
                        logger.info('Radio launch timing: launch=%r stage=websocket_sent at_ms=%d playlist=%s video=%s',
                                    launch_id, sent_at, playlist, video)

    async def receive(self):
        frame = asyncio.create_task(self.ws.receive_json())
        lost = asyncio.create_task(self.send_failed.wait())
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

    async def keepalive(self):
        # MV3 service workers otherwise sleep after about 30 seconds without messages.
        try:
            while True:
                await asyncio.sleep(20)
                await self.send({"ping": 1})
        except Exception:
            pass

    async def serve(self, lifecycle_lock):
        bridge, observations = self.bridge, self.observations
        loop = asyncio.get_running_loop()
        async with lifecycle_lock:
            conn_id = bridge.connect(self.send, loop)
        ping_task = asyncio.create_task(self.keepalive())
        try:
            observations.connection()
            logger.info("extension bridge connected")
            # A concurrent command/keepalive can fail while pairing or play
            # persistence runs off-thread. Starlette then marks the socket
            # disconnected before receive_json can observe a disconnect frame.
            while self.ws.application_state == WebSocketState.CONNECTED:
                msg = await self.receive()
                # No await separates this check from presence updates or reply
                # resolution. Only this event loop installs socket owners.
                if bridge.connection_id != conn_id:
                    break
                self.messages.handle(msg)
        except WebSocketDisconnect:
            pass
        finally:
            ping_task.cancel()
            # Socket cancellation must not skip its admitted observations.
            with CancelScope(shield=True):
                await asyncio.gather(ping_task, *self.messages.radio_tasks, return_exceptions=True)
                async with lifecycle_lock:
                    if bridge.disconnect(conn_id):
                        try:
                            await run_in_threadpool(observations.retire)
                        except Exception:
                            logger.warning("failed to drain bridge observations on disconnect", exc_info=True)
                        logger.info("extension bridge disconnected")


class BridgeMessages:
    """Interpret frames for one socket after its ownership has been checked."""

    def __init__(self, ctx, observations):
        self.ctx, self.observations = ctx, observations
        self.bridge = ctx.bridge
        self.store = getattr(ctx, 'store', None)
        self.radio_launch = None
        self.radio_playing = False
        self.last_duration = None
        self.radio_tasks = set()
        self.radio_end_lock = asyncio.Lock()

    def handle(self, msg):
        if not isinstance(msg, dict):
            logger.warning("malformed bridge frame, ignoring: %r", msg)
            return
        kind = msg.get("type")
        if kind in ('radio-launch-timing', 'queue-report', 'radio-launch-recovery'):
            self.diagnostics(kind, msg)
        elif kind == 'pevent' and msg.get('kind') == 'native-playing':
            self.native_playing(msg)
        elif kind == 'sensor-health':
            self.sensor_health(msg)
        elif kind == 'playback-levels':
            video = msg.get('videoId')
            if self.store is None or not isinstance(video, str) or not re.fullmatch(r'[A-Za-z0-9_-]{11}', video):
                return
            self.observations.submit_independent(
                record_levels, self.ctx, video, msg.get('playId'), msg.get('bucketCount'), msg.get('levels'))
        elif kind == 'player-closed':
            self.bridge.clear_players()
        elif kind == 'now-heartbeat':
            self.heartbeat(msg)
        elif kind == 'play':
            self.live_play(msg)
        elif kind == 'playback_ended':
            self.playback_ended(msg)
        elif kind == 'pevent':
            self.player_event(msg)
        else:
            self.reply(msg)

    def diagnostics(self, kind, msg):
        if kind == 'radio-launch-timing':
            if self.radio_launch and msg.get('launchId') == self.radio_launch[0] and msg.get('method') in (
                    'loaded-tab', 'tab-update', 'new-tab', 'failed'):
                stamps = [msg.get(key) for key in ('receivedAt', 'admittedAt', 'selectedAt', 'dispatchedAt')]
                if all(type(stamp) is int and 0 < stamp < 2**53 for stamp in stamps[:3]) and (
                        stamps[3] is None or type(stamps[3]) is int and 0 < stamps[3] < 2**53):
                    logger.info('Radio launch timing: launch=%r stage=browser method=%s '
                                'received_at_ms=%s lock_at_ms=%s tab_at_ms=%s dispatch_returned_at_ms=%s',
                                self.radio_launch[0], msg['method'], *stamps)
            return
        if kind == 'queue-report':
            # Log-only extension diagnostic. No application decision,
            # retry or completion reads this.
            logger.info('Extension queue report: %s', {key: (str(value)[:200] if not isinstance(value, bool) else value)
                for key, value in msg.items() if key != 'type'})
            return
        if kind == 'radio-launch-recovery':
            action = msg.get('action')
            if self.radio_launch and msg.get('launchId') == self.radio_launch[0] and action in (
                    'confirmed-native', 'confirmed-heartbeat', 'navigate', 'activate'):
                version = msg.get('extensionVersion')
                if not isinstance(version, str) or not re.fullmatch(r'[0-9]{1,5}(?:\.[0-9]{1,5}){0,3}', version):
                    version = 'unknown'
                logger.info('Radio launch timing: launch=%r stage=recovery action=%s extension_version=%s',
                            self.radio_launch[0], action, version)

    def native_playing(self, msg):
        player_playlist, video_id = msg.get('playlist'), msg.get('videoId')
        at, source = msg.get('playingAt'), msg.get('playingSource')
        now_ms = time.time_ns() // 1_000_000
        confirmed = (isinstance(video_id, str) and isinstance(player_playlist, str)
                     and type(at) is int and 0 < at <= now_ms
                     and source in ('media-event', 'media-sample')
                     and not (msg.get('paused') or msg.get('muted') or msg.get('volume') == 0))
        if self.radio_launch and not self.radio_playing:
            launch_id, video, playlist, sent_at = self.radio_launch
            if (confirmed and video_id == video and player_playlist.removeprefix('RDAMPL') == playlist
                    and sent_at <= at):
                logger.info('Radio launch timing: launch=%r stage=playing at_ms=%d websocket_to_playing_ms=%d '
                            'player_to_server_ms=%d source=%s', launch_id, at, at - sent_at, now_ms - at, source)
                self.radio_playing = True
        if (self.store is not None and confirmed and msg.get('activePlayback') is True
                and msg.get('brandKnown') is True and isinstance(msg.get('brandId', ''), str)
                and re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id) and player_playlist):
            self.observations.receive('live', {
                'videoId': video_id, 'playlist': player_playlist,
                'brandId': msg.get('brandId', ''), 'brandKnown': True, 'videoVerified': True,
                'metadataVerified': False,
                'nativeRadioStart': msg.get('newQueueStart') is not True,
                'newQueueStart': msg.get('newQueueStart') is True,
                'listeningId': msg.get('listeningId'),
                'timeZone': msg.get('timeZone')},
                getattr(self.ctx, 'now_fn', time.time)())

    def sensor_health(self, msg):
        try:
            counts = {key: max(0, int(msg.get(field) or 0)) for key, field in (
                ("ytm_tabs", "ytmTabs"), ("responding_tabs", "respondingTabs"),
                ("reinjected_tabs", "reinjectedTabs"), ("reloaded_tabs", "reloadedTabs"))}
        except (TypeError, ValueError):
            logger.warning("malformed sensor-health frame, ignoring: %r", msg)
            return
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
        self.bridge.update_sensor_health(health, clear_resumable=counts["ytm_tabs"] == 0)

    def heartbeat(self, msg):
        snapshot = None
        if msg.get("videoId") or msg.get("title"):
            previous, *_ = self.bridge.player_snapshot()
            snapshot = self.bridge.observe_player(
                _now_playing_snapshot(msg, previous), seen_at=time.monotonic())
        else:
            self.bridge.touch_now_playing(seen_at=time.monotonic())
        if snapshot is not None:
            if snapshot.get('duration_verified') and self.store is not None:
                duration_key = (snapshot.get('video_id') or msg.get('videoId'), snapshot.get('duration'))
                if duration_key != self.last_duration:
                    self.last_duration = duration_key
                    self.observations.receive('duration', msg, getattr(self.ctx, 'now_fn', time.time)())

    def live_play(self, msg):
        self.bridge.observe_player(_now_playing_snapshot(msg), seen_at=time.monotonic())
        if (msg.get("paused") or msg.get("muted") or msg.get("tabMuted")
                or msg.get("volume") == 0):
            return
        now = getattr(self.ctx, "now_fn", time.time)()
        if self.store is not None:
            self.observations.receive('live', msg, now)

    def playback_ended(self, msg):
        video_id = msg.get("videoId")
        playback_id = msg.get("playbackId")
        playlist = msg.get("playlist") if isinstance(msg.get("playlist"), str) else ""
        brand_id = msg.get("brandId") if isinstance(msg.get("brandId"), str) else ""
        brand_known = msg.get("brandKnown") is True
        output_ended = msg.get("outputEnded") is True
        if isinstance(video_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", video_id):
            if output_ended and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                self.bridge.track_ended(video_id, playback_id)
            radio = getattr(self.ctx, "radio", None)
            if radio is not None and hasattr(radio, "handle_playback_ended"):
                # Continuation can send a command back over this same socket.
                task = asyncio.create_task(self.continue_radio(radio, video_id=video_id,
                    playlist=playlist, playback_id=playback_id, brand_id=brand_id, brand_known=brand_known))
                self.radio_tasks.add(task)
                task.add_done_callback(self.radio_tasks.discard)

    async def continue_radio(self, radio, **event):
        try:
            async with self.radio_end_lock:
                await run_in_threadpool(radio.handle_playback_ended, **event)
        except Exception:
            logger.warning("failed to handle playback_ended", exc_info=True)

    def player_event(self, msg):
        now = getattr(self.ctx, "now_fn", time.time)()
        if msg.get("kind") == "mixed-ended":
            video_id, playback_id = msg.get("videoId"), msg.get("playbackId")
            if isinstance(video_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                self.bridge.track_ended(video_id, playback_id)
            return
        if msg.get('kind') == 'ended' and msg.get('outputEnded') is True:
            video_id = msg.get('videoId')
            if isinstance(video_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
                self.bridge.track_ended(video_id, msg.get('playbackId'))
        if msg.get("kind") == "state":
            self.bridge.update_player_state(
                msg.get("playbackId"), msg.get("videoId"),
                paused=msg.get("state") == "paused",
                ended=(msg["ended"] is True) if "ended" in msg else None,
                seen_at=time.monotonic(),
            )
        elif msg.get("kind") == "bye":
            self.bridge.bye_player(msg.get("playbackId"))
        if self.store is not None:
            self.observations.receive('player', msg, now)

    def reply(self, msg):
        try:
            req_id, status, body = int(msg["id"]), int(msg["status"]), msg["body"]
        except (KeyError, ValueError, TypeError):
            logger.warning("malformed bridge frame, ignoring: %r", msg)
            return
        self.bridge.resolve(req_id, status, body, source_timezone=msg.get("timeZone"),
                            response_headers=msg.get("headers"))
