"""Native playback observation/control. No session or playlist mutation policy."""
import json
import time
from dataclasses import dataclass
from urllib.parse import urlencode

from yt_playlist.core.bridge import BridgeError, PLAYBACK_PRESENCE_S, PreparedNavigation


class PlaybackUnavailable(Exception):
    pass


@dataclass(frozen=True)
class PlaybackRequest:
    playlist: str
    video_ids: tuple[str, ...]
    refresh: bool = False
    removed_current: tuple[str, int] | None = None
    advance_from: tuple[int, str] | None = None
    publication_pending: bool = False
    seed_playback: tuple[str, str] | None = None


@dataclass(frozen=True)
class PlaybackObservation:
    state: dict
    seen_at: float

    def player(self, playlist: str, *, allow_paused=False):
        player = self.state.get("player") or {}
        if ((player.get("paused") and not allow_paused) or player.get("playlist_ytm_id") != playlist
                or time.monotonic() - self.seen_at > PLAYBACK_PRESENCE_S):
            return None
        return player


class RadioPlayback:
    def __init__(self, bridge):
        self.bridge = bridge

    def current(self, *, allow_ended=False):
        playing = self.bridge.now_playing or {}
        seen = getattr(self.bridge, "now_playing_seen_at", None)
        if (not self.bridge.connected or seen is None or time.monotonic() - seen > PLAYBACK_PRESENCE_S
                or (playing.get("paused") and not (allow_ended and playing.get("ended")))
                or not playing.get("video_id")):
            return {}
        return playing

    @staticmethod
    def _payload(request: PlaybackRequest):
        payload = {"playlist": request.playlist, "videoIds": list(request.video_ids), "refresh": request.refresh}
        if request.seed_playback is not None:
            video, token = request.seed_playback
            payload['seedPlayback'] = {'videoId': video, 'playbackId': token}
        if request.removed_current is not None:
            video, index = request.removed_current
            payload['removedCurrent'] = {'videoId': video, 'afterIndex': index}
        if request.advance_from is not None:
            index, brand = request.advance_from
            payload['advanceFrom'] = {'index': index, 'brandId': brand}
            if request.publication_pending:
                payload['advanceFrom']['pending'] = True
        return {"type": "radio-session", **payload}

    def dispatch(self, request: PlaybackRequest):
        """Send desired queue state; observations, never a receipt, own progress."""
        try:
            return self.bridge.send_control(self._payload(request))
        except BridgeError:
            # The saved queue still commits. Maintenance retries reconciliation
            # after connection returns; a missing reply cannot reject a choice.
            return False

    def observe(self, request: PlaybackRequest) -> PlaybackObservation:
        payload = self._payload(request)
        try:
            status, body = self.bridge.request_control_sync(payload)
            result = json.loads(body)
            if status != 200 or not result.get("ok"):
                raise PlaybackUnavailable(result.get("error") or f"observer response {status}")
        except (BridgeError, ValueError) as exc:
            raise PlaybackUnavailable(str(exc)) from exc
        return PlaybackObservation(result, time.monotonic())

    def navigate(self, playlist: str, video: str, *, intent=None, launch_id=None,
                 prepare=None, cancelled=None, failed_video=None, continuation=False):
        frame = {"type": "navigate", "url":
                 "https://music.youtube.com/watch?" + urlencode({"v": video, "list": playlist})}
        if launch_id:
            frame['radioLaunchId'] = launch_id
        if continuation or failed_video is not None:
            frame['continuation'] = True
        if failed_video is not None:
            frame['radioRecovery'] = {'playlist': playlist, 'videoId': failed_video}
        if prepare is not None:
            frame = PreparedNavigation(frame, prepare, cancelled)
        return self.bridge.send_control(frame, intent=intent)
