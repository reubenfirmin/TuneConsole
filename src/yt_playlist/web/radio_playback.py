"""One-way extension commands, separate from playback presentation.

Sending a command never requires a completion response or now-playing event.
Do not use output reports to schedule preparation, mutate queues or retry
commands. Only the shared YouTube/local transition may monitor player state.
"""
from dataclasses import dataclass

from yt_playlist.core.bridge import BridgeError


@dataclass(frozen=True)
class PlaybackRequest:
    playlist: str
    video_ids: tuple[str, ...]
    refresh: bool = False
    advance_from: tuple[tuple[int, ...], str] | None = None
    seed_playback: tuple[str, str] | None = None
    local_after: tuple[int, ...] = ()
    video_id_groups: tuple[tuple[str, ...], ...] = ()
    enforce_next: tuple[str, int, str] | None = None


class RadioPlayback:
    def __init__(self, bridge):
        self.bridge = bridge

    @staticmethod
    def _payload(request: PlaybackRequest):
        payload = {"playlist": request.playlist, "videoIds": list(request.video_ids), "refresh": request.refresh}
        if request.video_id_groups and any(len(group) > 1 for group in request.video_id_groups):
            payload['videoIdGroups'] = [list(group) for group in request.video_id_groups]
        if request.seed_playback is not None:
            video, token = request.seed_playback
            payload['seedPlayback'] = {'videoId': video, 'playbackId': token}
        if request.advance_from is not None:
            indices, brand = request.advance_from
            payload['advanceFrom'] = {'indices': list(indices), 'brandId': brand}
            if request.local_after:
                payload['advanceFrom']['localAfter'] = list(request.local_after)
        if request.enforce_next is not None:
            next_video, next_index, ended_video = request.enforce_next
            payload['enforceNext'] = {
                'videoId': next_video,
                'index': next_index,
                'endedVideoId': ended_video,
            }
        return {"type": "radio-session", **payload}

    def dispatch(self, request: PlaybackRequest, *, intent=None):
        """Enqueue the desired state; execution and retries belong to Chrome."""
        try:
            return self.bridge.send_control(self._payload(request), intent=intent)
        except BridgeError:
            # The saved queue still commits. Maintenance retries reconciliation
            # after connection returns; a missing reply cannot reject a choice.
            return False
