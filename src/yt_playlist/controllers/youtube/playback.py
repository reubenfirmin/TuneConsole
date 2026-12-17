"""One-way extension commands, separate from playback presentation.

YouTube reports what is actually playing. While TuneConsole is active, its
saved queue determines what should play next, even if the listener changes
playlists inside Music. Alternate video IDs identify one recording, not a
change of queue. Stop releases the extension's control of the Music tab.

Sending a command never requires a completion response or now-playing event.
Do not use output reports to schedule preparation, mutate queues or retry
commands. Only the shared YouTube/local transition may monitor player state.
"""
from dataclasses import dataclass, field, replace
import logging
from threading import RLock
from typing import Callable

from yt_playlist.core.activity import WorkClosing
from yt_playlist.core.bridge import BridgeError
from yt_playlist.core.worker_coordinator import Again, BACKGROUND, INTERACTIVE

logger = logging.getLogger(__name__)


def _store_epoch(store):
    if store is None:
        return None
    read_view = getattr(store, 'read_view', None)
    if callable(read_view):
        with read_view() as reader:
            db_epoch = getattr(reader, 'db_epoch', None)
            return db_epoch() if callable(db_epoch) else None
    db_epoch = getattr(store, 'db_epoch', None)
    return db_epoch() if callable(db_epoch) else None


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


@dataclass
class QueueDelivery:
    """Delivery state belongs to a single explicit Play, never a player observation."""
    playlist_id: int
    intent: int | None
    seed: tuple[str | None, str] | None
    active: Callable[[], bool]
    published: Callable[[], None] | None = None
    require_seed: bool = False
    last_request: PlaybackRequest | None = None
    last_connection_id: int | None = None
    membership: tuple[str, str] | None = None
    publishing: bool = False
    dirty: bool = False
    retries: int = 0
    projection_number: int = 0
    observed_videos: Callable[[], dict[int, tuple[str, ...]]] | None = None
    last_sync_key: object = None
    lock: RLock = field(default_factory=RLock, repr=False)


class YouTubePlayback:
    def __init__(self, bridge, *, youtube=None, clients=None, request=None, work=None):
        self.bridge = bridge
        self.youtube = youtube
        self.clients = clients
        self.request = request
        self.work = work

    def current(self, delivery):
        return ((self.work is None or self.work.accepting) and delivery.active()
                and (delivery.intent is None or self.bridge.playback_intent_current(delivery.intent)))

    def cancel(self, delivery):
        if delivery:
            self.work.coordinator.cancel(f'playlist queue {id(delivery)}')
            self.work.coordinator.cancel(f'playlist publish {id(delivery)}')

    def release_queue(self, delivery):
        if delivery is None or delivery.intent is None:
            return
        # Stop has already made this delivery inactive. Serialize with the
        # last send, and let the bridge protect a newer explicit Play.
        with delivery.lock:
            try:
                self.bridge.send_control({'type': 'radio-session', 'stop': True}, intent=delivery.intent)
            except BridgeError:
                # The extension also releases control on backend shutdown.
                pass

    def schedule(self, delivery, *, publish=True):
        if not self.current(delivery):
            return

        def project():
            if not self.current(delivery):
                return
            if not publish:
                return self.send(delivery)
            mirror = self.youtube.mirror_state(delivery.playlist_id)
            # An existing copy only needs a one-way membership command. Enqueue
            # that before dispatching a queue that refers to the new songs.
            if delivery.require_seed and mirror and mirror['provider_playlist_id']:
                return self.sync(delivery)
            # A continuously edited queue can replace its tail while an earlier
            # publish is in flight. Let the extension see that selection now.
            self.send(delivery, mirror)
            # Reading the queue can outlast the session or app shutdown.
            if not self.current(delivery):
                return
            # Creation can block on HTTP. Leave the interactive reader free.
            self.work.schedule(f'playlist publish {id(delivery)}', lambda: self.sync(delivery),
                               priority=BACKGROUND, parallel=True)

        self.work.schedule(f'playlist queue {id(delivery)}', project, priority=INTERACTIVE)

    def send(self, delivery, mirror=None):
        if not self.current(delivery):
            return False
        # Disconnect releases Music. Deduplicate only within one connection
        # so even an unchanged queue reaches a reconnected extension.
        connection = getattr(self.bridge, 'connection_id', None)
        with delivery.lock:
            if delivery.last_connection_id != connection:
                delivery.last_request = delivery.last_sync_key = None
            delivery.projection_number += 1
            number = delivery.projection_number
        observed = delivery.observed_videos() if delivery.observed_videos else None
        observed_key = tuple(sorted(observed.items())) if observed else None
        epoch = _store_epoch(getattr(self.youtube, '_store', None)) if mirror is not None else None
        sync_key = ((mirror['provider_playlist_id'], mirror['local_revision'], mirror.get('account_id'),
                     delivery.seed, delivery.require_seed, observed_key, epoch)
                    if mirror is not None and epoch is not None else None)
        if sync_key is not None and delivery.last_request is not None and delivery.last_sync_key == sync_key:
            return False
        extra = {'observed_videos': observed} if observed else {}
        request = self.request(delivery.playlist_id, mirror=mirror, seed_playback=delivery.seed, **extra)
        if request is None or (delivery.require_seed and (
                not delivery.seed or delivery.seed[0] not in request.video_ids)):
            return False
        with delivery.lock:
            if number == delivery.projection_number and self.current(delivery):
                if delivery.last_request == request:
                    if sync_key is not None:
                        delivery.last_sync_key = sync_key
                    return False
                if self.dispatch(request, intent=delivery.intent):
                    delivery.last_request = request
                    delivery.last_connection_id = connection
                    delivery.last_sync_key = sync_key
                    return True
        return False

    def publish(self, delivery, mirror):
        """Coalesce overlapping edits without holding a lock over a provider call."""
        with delivery.lock:
            if delivery.publishing:
                delivery.dirty = True
                return
            delivery.publishing = True
        first = True
        try:
            while delivery.active():
                with delivery.lock:
                    delivery.dirty = False
                mirror = mirror if first else self.youtube.mirror_state(delivery.playlist_id)
                first = False
                if not mirror:
                    break
                key = mirror['provider_playlist_id'], mirror['local_revision']
                if not key[0] or delivery.membership != key:
                    sent = self.youtube.publish_membership(delivery.playlist_id, self.clients() or {})
                    mirror = self.youtube.mirror_state(delivery.playlist_id)
                    if not mirror:
                        break
                    if sent:
                        delivery.membership = sent
                        if delivery.published and self.current(delivery):
                            delivery.published()
                        if mirror['provider_playlist_id'] and (
                                mirror['provider_playlist_id'], mirror['local_revision']) != sent:
                            continue
                with delivery.lock:
                    if not delivery.dirty:
                        delivery.publishing = False
                        return mirror
        except BaseException:
            with delivery.lock:
                delivery.publishing = False
            raise
        with delivery.lock:
            delivery.publishing = False
        return mirror

    def sync(self, delivery):
        if not delivery.active():
            return False
        mirror = self.youtube.mirror_state(delivery.playlist_id)
        if not mirror:
            return False
        prev_membership = delivery.membership
        try:
            latest = self.publish(delivery, mirror)
        except WorkClosing:
            raise
        except Exception:
            if not mirror['provider_playlist_id'] and delivery.retries < 3:
                delivery.retries += 1
                logger.warning('Playlist creation deferred', exc_info=True)
                return Again((0, .5, 1)[delivery.retries - 1])
            raise
        if latest is None:
            return False
        dispatched = bool(self.send(delivery, latest))
        if not latest['provider_playlist_id'] and delivery.retries < 3:
            delivery.retries += 1
            return Again(2)
        delivery.retries = 0
        return (delivery.membership != prev_membership) or dispatched

    def ended(self, delivery, position, *, video_id, playlist='', playback_id=None,
              brand_id='', brand_known=False):
        if not self.current(delivery):
            return False
        observed = delivery.observed_videos() if delivery.observed_videos else None
        extra = {'observed_videos': observed} if observed else {}
        request = self.request(delivery.playlist_id, seed_playback=delivery.seed, **extra)
        if request is None or request.advance_from is None:
            return False
        if not brand_known or brand_id != request.advance_from[1]:
            return False
        groups = request.video_id_groups or tuple((vid,) for vid in request.video_ids)
        matches = [i for i, group in enumerate(groups) if video_id in group]
        if not matches:
            return False
        index = next((i for i in matches if i >= max(0, position)), matches[-1])
        if index in request.local_after or index + 1 >= len(request.video_ids):
            return False
        enforced = replace(request, enforce_next=(request.video_ids[index + 1], index + 1, video_id))
        with delivery.lock:
            if self.current(delivery) and self.dispatch(enforced, intent=delivery.intent):
                delivery.last_request = enforced
                delivery.last_sync_key = None
                return True
        return False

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


def native_queue_request(youtube, accounts, queue, playlist_id, *, mirror=None, seed_playback=None,
                         observed_videos=None):
    mirror = mirror or youtube.mirror_state(playlist_id)
    if not mirror or not mirror['provider_playlist_id']:
        return None
    projected = youtube.projection(mirror)
    if not projected:
        return None
    entries = queue(playlist_id)
    if seed_playback and not seed_playback[0]:
        first = entries[0] if entries else {}
        seed_playback = ((first['videoId'], seed_playback[1])
                         if first.get('source') == 'youtube' and first.get('videoId') else None)
    positions = {item['local_id']: index for index, item in enumerate(projected)}
    boundaries, local_after = [], []
    for current, following in zip(entries, entries[1:]):
        index = positions.get(current.get('occurrenceId'))
        if current.get('source') != 'youtube' or index is None:
            continue
        if following.get('source') == 'local':
            local_after.append(index)
        elif (following.get('source') == 'youtube'
                and positions.get(following.get('occurrenceId')) == index + 1):
            boundaries.append(index)
    account = next((account for account in accounts.get_accounts()
                    if account.id == mirror['account_id']), None)
    entry_by_id = {entry['id']: entry for entry in mirror.get('entries', ())}
    observed_videos = observed_videos or {}
    video_id_groups = tuple(
        tuple(dict.fromkeys([
            item['video_id'],
            *(entry_by_id.get(item['local_id'], {}).get('youtube_ids') or ()),
            *(observed_videos.get(item['local_id']) or ()),
        ]))
        for item in projected
    )
    # Give the companion every safe native boundary. It must not need another
    # backend reply between already saved songs. A local successor is a source
    # handoff: suppress native autoplay there until the shared player has
    # confirmed all Music tabs paused and acquired local audio.
    return PlaybackRequest(mirror['provider_playlist_id'],
        tuple(item['video_id'] for item in projected), refresh=True,
        advance_from=(tuple(boundaries), account.brand_account_id or '') if account else None,
        local_after=tuple(local_after), seed_playback=seed_playback,
        video_id_groups=video_id_groups)
