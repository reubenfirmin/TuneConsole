"""Timeline preview checks for TV preparation and playback."""
from io import BytesIO
import time
from PIL import Image

from yt_playlist.integrations.youtube_music import storyboards
from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.domain_lock import DomainLock
from yt_playlist.controllers.visual_inspection import VisualInspection
from yt_playlist.rec.storyboard_frames import SURFACE, VERSION, TIMES, LIMIT, RETRY_S, MAX_PIXELS, samples, compare


def cached(store, video_id, now):
    return _current_verdict((store.rec_proposals.get_proposals(SURFACE) or {}).get(video_id), now)


def _current_verdict(value, now):
    if (isinstance(value, dict) and value.get('version') == VERSION
            and value.get('verdict') in {'static', 'moving', 'unknown'}
            and (value['verdict'] != 'unknown' or now < value.get('retry_at', 0))):
        return value
    return None


def static_ids(store):
    return store.tv.static_ids(VERSION)


def _read_image(url, deadline):
    image = Image.open(BytesIO(storyboards.read(url, deadline)))
    if image.width * image.height > MAX_PIXELS:
        raise ValueError('Timeline sheet is too large')
    image.load()
    return image


class Inspector:
    def __init__(self):
        self.lock = DomainLock('TV inspection')
        self.pending = set()

    def inspect(self, store, client, item, now):
        return VisualInspection(cached=lambda video, at: cached(store, video, at),
            publish=store.tv.publish_visual, storyboard=getattr(client, 'get_video_storyboard', lambda video: {}),
            read_image=_read_image, lock=self.lock, pending=self.pending,
            monotonic=time.monotonic).inspect(item, now)

    def inspect_pool(self, store, client, items, now, limit):
        """Check one batch of retained videos, including retries for missing previews."""
        results = store.rec_proposals.get_proposals(SURFACE) or {}
        pending = [item for item in items if not _current_verdict(results.get(item['video_id']), now)]
        # A retry can come due before a full pool has had its first pass.
        pending.sort(key=lambda item: results.get(item['video_id'], {}).get('at', 0))
        for item in pending[:limit]:
            check_cancellable_work()
            self.inspect(store, client, item, now)
        return len(pending) > limit
