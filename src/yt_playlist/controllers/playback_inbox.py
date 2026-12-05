"""Capture, inspect and acknowledge the ordered playback queue."""
from contextlib import contextmanager
from copy import deepcopy
import logging
import threading
import uuid

from yt_playlist.core.playback_inbox_file import validate_capture

log = logging.getLogger(__name__)


class PlaybackInbox:
    def __init__(self, file):
        self.file = file
        self.path = file.path
        self.replaying = threading.Lock()
        self._capture_lock = threading.RLock()
        self.wake = lambda: None

    def capture(self, kind, identity, body, now):
        capture = uuid.uuid4().hex
        row = dict(capture_id=capture, kind=kind, account_id=identity, observed_at=now, body=body,
                   video_id=body.get('video_id' if kind == 'rating' else 'videoId'),
                   rating_status=body.get('status') if kind == 'rating' else None)
        validate_capture(row)
        with self._capture_lock:
            self.file.append(row)
        try:
            self.wake()
        except RuntimeError:
            # Publication succeeded. Shutdown can close worker admission before
            # the wakeup; the durable record will be applied after restart.
            log.debug('Observation retained for the next worker start', exc_info=True)
        return capture

    def record(self, kind, data, now, *, deduplicate=False, validate=None):
        """Publish one copy; pending lookups and retention read the same data."""
        with self._capture_lock:
            if validate is not None and not validate():
                return False
            if deduplicate and kind == 'choice_offer' and self.get(data['record']['id']) is not None:
                return True
            self.capture(kind, None, {'data': data}, now)
        return True

    def get(self, identity):
        for row in self.file.rows(kind='choice_offer'):
            offer = row['body']['data']['record']
            if offer and offer['id'] == identity:
                return deepcopy(offer)

    def context(self, identity):
        for row in self.file.rows(kind='choice_offer'):
            if row['body']['data']['record']['id'] == identity:
                return deepcopy(row['body']['data']['context'])

    def artifacts(self):
        result = set()
        for row in self.file.rows(kind='choice_offer'):
            data = row['body']['data']
            result.update(identity for identity in
                (data['context'].get('artifact'), data['record'].get('album_pool')) if identity)
        return result

    def opportunities(self):
        result = set()
        for row in self.file.rows():
            if row['kind'] == 'choice_offer':
                result.add(row['body']['data']['record']['id'])
            elif row['kind'] == 'choice_response':
                result.add(row['body']['data']['opportunity_id'])
        return result

    @contextmanager
    def protection(self):
        with self._capture_lock:
            yield self.artifacts(), self.opportunities()

    def pending(self):
        return sum(1 for _ in self.file.rows())

    def next(self):
        return next(self.file.rows(), None)

    def rating(self, identity, video):
        for row in reversed(list(self.file.rows())):
            if row['kind'] == 'rating' and row['account_id'] == identity and row['video_id'] == video:
                return {'status': row['rating_status'], 'observed_at': row['observed_at'], 'source': 'api'}
            if (row['kind'] == 'recording_rating' and row['account_id'] == identity
                    and video in row['body']['data']['videos']):
                return {'status': row['body']['data']['status'], 'observed_at': row['observed_at'], 'source': 'action'}
        return None

    def local_rating(self, recording_id):
        for row in reversed(list(self.file.rows())):
            if row['kind'] not in {'local_rating', 'recording_rating'}:
                continue
            if row['body']['data']['recording_id'] == recording_id:
                return row['body']['data']['status']

    def recording_rating(self, recording_id):
        for row in reversed(list(self.file.rows(kind='recording_rating'))):
            if row['body']['data']['recording_id'] == recording_id:
                return row

    def acknowledge(self, capture):
        self.file.acknowledge(capture)
