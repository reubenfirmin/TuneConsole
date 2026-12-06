"""One append-only worker ledger, rotated by UTC completion date."""
import json
import logging
import math
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)
RETAIN_DAYS = 3


class WorkerLedger:
    def __init__(self, directory, *, retain_days=RETAIN_DAYS):
        self.directory = Path(directory)
        self.retain_days = retain_days
        self._lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._offsets, self._latest, self._phases = {}, {}, {}
        self._runs = []
        self._read_at = None
        self._pruned_day = None

    def _prune_locked(self, current_day):
        if self.retain_days is None or current_day == self._pruned_day:
            return
        cutoff = (current_day - timedelta(days=self.retain_days)).isoformat()
        for path in self.directory.glob('????-??-??.jsonl'):
            if path.stem < cutoff:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    log.warning('Unable to remove expired worker ledger %s', path.name)
        self._pruned_day = current_day

    def append(self, record):
        current_day = datetime.fromtimestamp(record['finished_at'], timezone.utc).date()
        day = current_day.isoformat()
        encoded = json.dumps(record, ensure_ascii=False, allow_nan=False).encode('utf-8') + b'\n'
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            with (self.directory / f'{day}.jsonl').open('ab+') as stream:
                if stream.tell():
                    stream.seek(-1, 2)
                    if stream.read(1) != b'\n':
                        stream.write(b'\n')
                stream.write(encoded)
            self._prune_locked(current_day)

    def records(self, *, timings=False, since=None):
        """Read run or phase facts; an interrupted line cannot hide later records."""
        first_day = datetime.fromtimestamp(since, timezone.utc).date().isoformat() if since is not None else None
        records = []
        for path in sorted(self.directory.glob('????-??-??.jsonl')):
            if first_day is not None and path.stem < first_day:
                continue
            for _, row in self._read(path, 0, path.stat().st_size):
                if row is None or (row.get('kind') == 'phases') != timings:
                    continue
                if since is None or row['finished_at'] >= since:
                    records.append(row)
        return records

    def audit(self, now_fn):
        """Read appended bytes once; retain only the audit's windows and latest runs."""
        with self._read_lock:
            now = now_fn()
            files = [(path, path.stat()) for path in sorted(self.directory.glob('????-??-??.jsonl'))]
            current = {path.name: ((stat.st_dev, stat.st_ino), stat.st_size) for path, stat in files}
            if (self._read_at is not None and now < self._read_at
                    or any(name not in current or current[name][0] != identity
                           or current[name][1] < offset for name, (identity, offset) in self._offsets.items())):
                self._offsets.clear()
                self._latest.clear()
                self._phases.clear()
                self._runs.clear()
            self._runs = [row for row in self._runs if row['finished_at'] >= now - 86400]
            self._phases = {key: row for key, row in self._phases.items() if row['finished_at'] >= now - 3600}
            for path, stat in files:
                identity = stat.st_dev, stat.st_ino
                _, offset = self._offsets.get(path.name, (identity, 0))
                changed = self._read(path, offset, stat.st_size) if offset < stat.st_size else ()
                for offset, row in changed:
                    if row is None:
                        continue
                    if row.get('kind') == 'phases':
                        if row['finished_at'] >= now - 3600:
                            self._phases[row['id']] = row
                    else:
                        previous = self._latest.get(row['job'])
                        if previous is None or row['finished_at'] >= previous['finished_at']:
                            self._latest[row['job']] = row
                        if row['finished_at'] >= now - 86400:
                            self._runs.append(row)
                self._offsets[path.name] = identity, offset
            self._read_at = now
            older = [row for row in self._latest.values() if row['finished_at'] < now - 86400]
            return (*self._runs, *older), tuple(self._phases.values())

    @staticmethod
    def _read(path, offset, limit):
        # Appends never alter a completed line. A bounded prefix can be read
        # without the append lock; an unfinished last line is retried next time.
        with path.open('rb') as stream:
            stream.seek(offset)
            while offset < limit:
                line = stream.readline(limit - offset)
                if not line.endswith(b'\n'):
                    break
                offset += len(line)
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError('Invalid worker record')
                    fields = ('started_at', 'finished_at')
                    if not all(isinstance(row.get(key), (int, float)) and math.isfinite(row[key]) for key in fields):
                        raise ValueError('Invalid worker interval')
                    if row.get('kind') == 'phases':
                        if (not isinstance(row.get('id'), str) or row['finished_at'] < row['started_at']
                                or not isinstance(row.get('phases'), list)):
                            raise ValueError('Invalid worker phases')
                        for phase in row['phases']:
                            if (not isinstance(phase, dict) or not isinstance(phase.get('job'), str)
                                    or phase.get('phase') not in {'read', 'finalize'}
                                    or not all(isinstance(phase.get(key), (int, float)) and math.isfinite(phase[key])
                                               for key in (*fields, 'call_duration'))
                                    or not row['started_at'] <= phase['started_at'] <= phase['finished_at'] <= row['finished_at']
                                    or phase['call_duration'] < 0):
                                raise ValueError('Invalid worker phase interval')
                    elif (not isinstance(row.get('job'), str) or not isinstance(row.get('status'), str)
                            or not isinstance(row.get('duration'), (int, float))
                            or not math.isfinite(row['duration']) or row['duration'] < 0):
                        raise ValueError('Invalid worker execution')
                except (ValueError, UnicodeError):
                    log.warning('Ignoring an incomplete worker ledger record in %s', path.name)
                    row = None
                yield offset, row
