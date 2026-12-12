"""FAO observation records. Publishing one event never rewrites the backlog.

Observation capture stores data, never executable callbacks or SQL. The single
coordinator projects it later. Frontend rating commands use its priority writer
directly and retain already-applied records here for background follow-up.
"""
from contextlib import contextmanager
import json
import math
import os
import re
import time

from yt_playlist.core import fao
from yt_playlist.core.file_paths import root_for_database


MAX_CAPTURE_BYTES = 1024 * 1024
KINDS = {'rating', 'recording_rating', 'player', 'live', 'local_rating', 'local_listen', 'duration',
         'choice_offer', 'choice_response', 'editorial', 'story', 'discovery',
         'served', 'action', 'listen_start', 'album_notes', 'album_catalog'}
STATUSES = {'LIKE', 'DISLIKE', 'INDIFFERENT'}


def inbox_path(database, memory_key=None):
    return root_for_database(database, memory_key, 'playback-feedback') / 'inbox.json'


def empty():
    return {'format': 1, 'sequence': 0, 'captures': []}


def read(path):
    """Read-only inspection, including a pre-upgrade queue in a frozen library."""
    try:
        return decode(fao.read(path).bytes)
    except FileNotFoundError:
        root = path.parent / 'records'
        rows = [json.loads(fao.read(record).bytes) for record in sorted(root.glob('*.json'))]
        return {'format': 3, 'sequence': max((row['sequence'] for row in rows), default=0),
                'captures': rows}


def decode(data):
    queue = json.loads(data)
    if (not isinstance(queue, dict) or queue.get('format') != 1
            or type(queue.get('sequence')) is not int or queue['sequence'] < 0
            or not isinstance(queue.get('captures'), list)):
        raise ValueError('Invalid playback feedback queue')
    return queue


def validate_capture(row):
    if (not isinstance(row['capture_id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', row['capture_id'])
            or type(row.get('sequence', 1)) is not int or row.get('sequence', 1) < 1
            or row['kind'] not in KINDS
            or (type(row['account_id']) is not int and
                (row['account_id'] is not None or row['kind'] in {'rating', 'player', 'live'}))
            or type(row['observed_at']) not in (int, float)
            or not math.isfinite(row['observed_at']) or row['rating_status'] not in STATUSES | {None}
            or not isinstance(row['body'], dict)):
        raise ValueError('Invalid playback capture')
    envelope = {key: row[key] for key in ('capture_id', 'kind', 'body')}
    envelope['format'] = 1
    if len(json.dumps(envelope, allow_nan=False, separators=(',', ':')).encode()) > MAX_CAPTURE_BYTES:
        raise ValueError('Playback observation exceeds its storage budget')


@contextmanager
def fence(path, *, read_only=False):
    with path.open('rb' if read_only else 'a+b') as stream:
        deadline = time.monotonic() + 5
        while (unlock := fao._try_file_lock(stream, exclusive=True)) is None:
            if time.monotonic() >= deadline:
                raise TimeoutError('Playback feedback admission is busy')
            time.sleep(.025)
        try:
            yield
        finally:
            unlock()


class InboxFile:
    def __init__(self, path):
        self.path = path
        self.records = path.parent / 'records'
        self.sequence = path.parent / 'sequence'
        self.version = path.parent / 'format'
        self._upgrade()

    @contextmanager
    def admission(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with fence(self.path.with_suffix('.lock')):
            yield

    def _record(self, row):
        return self.records / f"{row['sequence']:020d}-{row['kind']}-{row['capture_id']}.json"

    def _publish(self, row):
        validate_capture(row)
        fao.write(self._record(row), fao.Content(json.dumps(row, allow_nan=False,
            separators=(',', ':')).encode()))

    def _upgrade(self):
        if self.version.exists() and fao.read(self.version).bytes == b'3':
            return
        with self.admission():
            queue = decode(fao.read(self.path).bytes) if self.path.exists() else empty()
            sequences = [row['sequence'] for row in queue['captures']]
            captures = [row['capture_id'] for row in queue['captures']]
            if len(set(sequences)) != len(sequences) or len(set(captures)) != len(captures):
                raise ValueError('Duplicate playback journal identity or sequence')
            self.records.mkdir(parents=True, exist_ok=True)
            for row in queue['captures']:
                self._publish(row)
            self._save_sequence(max(queue['sequence'], self._sequence(), max(sequences, default=0)))
            saved = {row['capture_id']: row for row in self.rows()}
            if any(saved.get(row['capture_id']) != row for row in queue['captures']):
                raise ValueError('Playback journal upgrade did not preserve its observations')
            # Only the old envelope reader lives here. New records and all
            # lookups share body.data, so replay and retention cannot diverge.
            for row in saved.values():
                if 'data' in row['body']:
                    row['body'] = {'data': row['body']['data']}
                    self._publish(row)
            if self.path.exists():
                fao.delete(self.path)
            fao.write(self.version, fao.Content(b'3'))

    def upgrade_records(self, transform):
        """Rewrite pending observations in place during an application upgrade.

        Identities and ordering are unchanged. Each atomic publication is a
        complete event, so interrupted migrations can repeat this conversion.
        """
        with self.admission():
            for row in self.rows():
                self._publish(transform(row))

    def _sequence(self):
        try:
            return int(fao.read(self.sequence).bytes)
        except FileNotFoundError:
            return 0

    def _save_sequence(self, value):
        fao.write(self.sequence, fao.Content(str(value).encode()))

    def append(self, row):
        with self.admission():
            self.records.mkdir(parents=True, exist_ok=True)
            row['sequence'] = self._sequence() + 1
            self._save_sequence(row['sequence'])
            self._publish(row)

    def names(self):
        """Published record names in arrival order, from one directory read.

        Names carry sequence and kind, so one listing can serve a whole worker
        turn. Plain strings keep that affordable with a long backlog.
        """
        try:
            found = os.listdir(self.records)
        except FileNotFoundError:
            return []
        return sorted(name for name in found if name.endswith('.json'))

    def rows(self, *, kind=None, kinds=None, ordered=False, after=0, through=None, names=None):
        for name in self.names() if names is None else names:
            sequence = int(name[:20])
            if sequence <= after:
                continue
            if through is not None and sequence > through:
                break
            named = name[21:].split('-', 1)[0]
            if kind is not None and named != kind or kinds is not None and named not in kinds:
                continue
            path = self.records / name
            try:
                row = json.loads(fao.read(path).bytes)
            except FileNotFoundError:
                continue  # A committed projection may be acknowledging it now.
            except fao.FileChanged:
                if ordered:
                    raise  # A busy earlier entry cannot be passed by a later update.
                continue
            validate_capture(row)
            yield row

    def pending(self):
        """Count published captures without opening their payloads."""
        try:
            return sum(1 for name in os.listdir(self.records) if name.endswith('.json'))
        except FileNotFoundError:
            return 0

    def has_kinds(self, kinds):
        """Check whether any queued capture matches kinds without opening payloads."""
        try:
            found = os.listdir(self.records)
        except FileNotFoundError:
            return False
        return any(name.endswith('.json') and name[21:].split('-', 1)[0] in kinds for name in found)

    def acknowledge(self, capture):
        removed = []
        with self.admission():
            for path in self.records.glob(f'*-{capture}.json'):
                self._delete(path)
                removed.append(path.name)
        return removed

    def still_pending(self, row):
        return self._record(row).is_file()

    def discard(self, row):
        """Acknowledge a record already in hand, without searching for it."""
        with self.admission():
            self._delete(self._record(row))

    def _delete(self, path):
        # A foreground lookup can briefly hold a shared FAO reader. Delete
        # declines that lease; silently treating it as an ack would deliver
        # the rating and its native Skip again.
        deadline = time.monotonic() + 5
        while not fao.delete(path) and path.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError('Playback feedback acknowledgement is busy')
            time.sleep(.01)

    def mark_projected(self, row):
        """Retain delivery work only after its local transaction committed."""
        with self.admission():
            self._publish({**row, 'projected': True})

    def mark_frontend_applied(self, row):
        """Keep the remaining worker job durable after its quick local update."""
        with self.admission():
            self._publish({**row, 'frontend_applied': True})
