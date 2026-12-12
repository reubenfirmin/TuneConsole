"""Capture, inspect and acknowledge the ordered playback queue."""
from contextlib import contextmanager
from copy import deepcopy
import logging
import threading
import uuid

from yt_playlist.core import fao
from yt_playlist.core.playback_inbox import PlaybackFeedbackPending
from yt_playlist.core.playback_inbox_file import validate_capture

log = logging.getLogger(__name__)
PLAYER_RATING_SCAN_LIMIT = 64


class PlaybackInbox:
    def __init__(self, file):
        self.file = file
        self.path = file.path
        self.replaying = threading.Lock()
        self.frontend_replaying = threading.Lock()
        self.frontend_sequence = 0
        self._capture_lock = threading.RLock()
        # A producer checking for duplicates can wait for journal publication.
        # Journal acknowledgements must only need the index lock.
        self._offer_lock = threading.Lock()
        self._offer_files = {}
        self._file_offers = {}
        self.wake = lambda: None

    def capture(self, kind, identity, body, now):
        return self.capture_record(kind, identity, body, now)['capture_id']

    def capture_record(self, kind, identity, body, now):
        capture = uuid.uuid4().hex
        row = dict(capture_id=capture, kind=kind, account_id=identity, observed_at=now, body=body,
                   video_id=body.get('video_id' if kind == 'rating' else 'videoId'),
                   rating_status=body.get('status') if kind == 'rating' else None)
        validate_capture(row)
        with self._capture_lock:
            self.file.append(row)
            if kind == 'choice_offer':
                self._index_offer(row)
        try:
            self.wake()
        except RuntimeError:
            # Publication succeeded. Shutdown can close worker admission before
            # the wakeup; the durable record will be applied after restart.
            log.debug('Observation retained for the next worker start', exc_info=True)
        return row

    def record(self, kind, data, now, *, deduplicate=False, validate=None, already_saved=None):
        """Publish one copy; pending lookups and retention read the same data."""
        with self._capture_lock:
            if validate is not None and not validate():
                return False
            if deduplicate and kind == 'choice_offer':
                identity = data['record']['id']
                # Publication can finish between these reads. Check the queue
                # first, then saved evidence, before admitting another copy.
                if (self.get(identity) is not None
                        or (already_saved is not None and already_saved(identity))):
                    return True
            self.capture(kind, None, {'data': data}, now)
        return True

    def _index_offer(self, row):
        record = (row['body'].get('data') or {}).get('record')
        if isinstance(record, dict) and record.get('id') is not None:
            with self._offer_lock:
                if self.file.still_pending(row):
                    name = self.file._record(row).name
                    self._offer_files[record['id']] = name
                    self._file_offers[name] = record['id']

    def _forget_offer(self, name):
        identity = self._file_offers.pop(name, None)
        if self._offer_files.get(identity) == name:
            del self._offer_files[identity]

    def _cached_offer(self, identity):
        with self._offer_lock:
            cached = self._offer_files.get(identity)
        if cached is not None:
            for row in self.file.rows(kind='choice_offer', names=(cached,)):
                offer = row['body']['data']['record']
                if offer and offer['id'] == identity:
                    return row
            with self._offer_lock:
                self._forget_offer(cached)

    def _offer_row(self, identity):
        if (row := self._cached_offer(identity)) is not None:
            return row
        # Only prune names known before this listing. A concurrent capture
        # can publish immediately after the directory was read.
        with self._offer_lock:
            known = set(self._file_offers)
        names = [name for name in self.file.names()
                 if name[21:].split('-', 1)[0] == 'choice_offer']
        with self._offer_lock:
            for name in known.difference(names):
                self._forget_offer(name)
            unknown = [name for name in names if name not in self._file_offers]
        for row in self.file.rows(kind='choice_offer', names=unknown):
            self._index_offer(row)
        # Another cold reader or producer may have indexed it during the scan.
        return self._cached_offer(identity)

    def get(self, identity):
        row = self._offer_row(identity)
        return deepcopy(row['body']['data']['record']) if row is not None else None

    def context(self, identity):
        row = self._offer_row(identity)
        return deepcopy(row['body']['data']['context']) if row is not None else None

    def artifacts(self):
        result = set()
        for row in self.file.rows(kind='choice_offer'):
            data = row['body']['data']
            result.update(identity for identity in
                (data['context'].get('artifact'), data['record'].get('album_pool')) if identity)
        return result

    def opportunities(self):
        result = set()
        for row in self.file.rows(kinds=('choice_offer', 'choice_response')):
            if row['kind'] == 'choice_offer':
                result.add(row['body']['data']['record']['id'])
            elif row['kind'] == 'choice_response':
                result.add(row['body']['data']['opportunity_id'])
        return result

    def has_choice_captures(self):
        """Filename-only presence check for queued choice offers or responses."""
        return self.file.has_kinds(('choice_offer', 'choice_response'))

    @contextmanager
    def protection(self):
        with self._capture_lock:
            yield self.artifacts(), self.opportunities()

    def pending(self):
        return self.file.pending()

    def next(self):
        return next(self.file.rows(), None)

    def rating(self, identity, video):
        rows = list(self.file.rows(kinds=('rating', 'recording_rating')))
        for row in sorted(rows, key=lambda row: row['sequence'], reverse=True):
            if row['kind'] == 'rating' and row['account_id'] == identity and row['video_id'] == video:
                return {'status': row['rating_status'], 'observed_at': row['observed_at'], 'source': 'api'}
            if (row['kind'] == 'recording_rating' and row['account_id'] == identity
                    and video in row['body']['data']['videos']):
                return {'status': row['body']['data']['status'], 'observed_at': row['observed_at'], 'source': 'action'}
        return None

    def sync_rating_protections(self, identity, *, player_limit=PLAYER_RATING_SCAN_LIMIT):
        """Inspect queued ratings for one account in a single directory listing.

        Unprojected rating records and confirmed native `player` rate events are
        returned in `skip_videos` so sync does not overwrite their provenance or
        timestamp before replay. Already-projected `recording_rating` and `rating`
        records are returned in `action_statuses` so stale sync statuses cannot
        override them while delivery or acknowledgement is pending.
        """
        names = self.file.names()
        rating_names = []
        player_names = []
        for name in names:
            kind = name[21:].split('-', 1)[0]
            if kind in ('rating', 'recording_rating'):
                rating_names.append(name)
            elif kind == 'player':
                player_names.append(name)
        if len(player_names) > player_limit:
            raise PlaybackFeedbackPending('Playback feedback is awaiting local replay; retry this sync')
        skip_videos, action_statuses = set(), {}
        try:
            for row in self.file.rows(names=rating_names, ordered=True):
                if row['account_id'] != identity:
                    continue
                if row['kind'] == 'rating':
                    video = row['video_id']
                    if video:
                        if not row.get('frontend_applied'):
                            skip_videos.add(video)
                        else:
                            action_statuses[video] = row['rating_status']
                elif row['kind'] == 'recording_rating':
                    data = row['body']['data']
                    status = data['status']
                    unprojected = not row.get('frontend_applied')
                    for video in data['videos']:
                        if unprojected:
                            skip_videos.add(video)
                        else:
                            action_statuses[video] = status
            if player_names:
                from yt_playlist.controllers.playback_observations import player_projection
                for row in self.file.rows(names=player_names, ordered=True):
                    if row['account_id'] != identity:
                        continue
                    if (row['body'].get('kind') or '').strip() != 'rate':
                        continue
                    projected = player_projection(row['body'])
                    if projected['rating'] is not None and projected['video']:
                        skip_videos.add(projected['video'])
        except fao.FileChanged as exc:
            raise PlaybackFeedbackPending('Playback feedback is awaiting local replay; retry this sync') from exc
        return skip_videos, action_statuses

    def acknowledge(self, capture):
        removed = self.file.acknowledge(capture)
        with self._offer_lock:
            for name in removed:
                self._forget_offer(name)

    def discard(self, row):
        self.file.discard(row)
        if row['kind'] == 'choice_offer':
            with self._offer_lock:
                self._forget_offer(self.file._record(row).name)
