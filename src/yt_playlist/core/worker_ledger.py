"""Append-only worker ledgers, rotated by UTC completion date."""
import json
import logging
import math
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)
RETAIN_DAYS = 3
PHASE_RETAIN_DAYS = 1
PHASE_PREFIX = 'phases-'


def _is_finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _valid_span(span, start, end):
    return (isinstance(span, list) and len(span) == 2
            and _is_finite_number(span[0]) and _is_finite_number(span[1])
            and start <= span[0] <= span[1] <= end)


def _validate_phase_summary(row):
    start, end = row['started_at'], row['finished_at']
    read, finalize, jobs = row.get('read'), row.get('finalize'), row.get('jobs')
    if (not _is_finite_number(read) or read < 0
            or not _is_finite_number(finalize) or finalize < 0
            or read + finalize > (end - start) + 1e-6
            or not isinstance(jobs, dict)):
        raise ValueError('Invalid worker phase summary')
    for key in ('read_span', 'finalize_span'):
        if key in row and row[key] is not None and not _valid_span(row[key], start, end):
            raise ValueError('Invalid worker phase span')
    for job_name, stats in jobs.items():
        if not isinstance(job_name, str) or not isinstance(stats, dict):
            raise ValueError('Invalid worker job summary')
        j_read, j_fin = stats.get('read'), stats.get('finalize')
        max_fin = stats.get('max_finalize')
        if (not _is_finite_number(j_read) or j_read < 0
                or not _is_finite_number(j_fin) or j_fin < 0
                or (max_fin is not None and (not _is_finite_number(max_fin) or max_fin < 0))):
            raise ValueError('Invalid worker job phase values')
        for key in ('read_span', 'finalize_span'):
            if key in stats and stats[key] is not None and not _valid_span(stats[key], start, end):
                raise ValueError('Invalid worker job phase span')


class WorkerLedger:
    def __init__(self, directory, *, retain_days=RETAIN_DAYS, phase_retain_days=PHASE_RETAIN_DAYS):
        self.directory = Path(directory)
        self.retain_days = retain_days
        self.phase_retain_days = phase_retain_days
        self._lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._offsets, self._latest, self._phases = {}, {}, {}
        self._runs = []
        self._read_at = None
        self._pruned_day = None
        self._audit_cache = None

    def _prune_locked(self, current_day):
        if self.retain_days is None or current_day == self._pruned_day:
            return
        run_cutoff = (current_day - timedelta(days=self.retain_days)).isoformat()
        for path in self.directory.glob('????-??-??.jsonl'):
            if path.stem < run_cutoff:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    log.warning('Unable to remove expired worker ledger %s', path.name)
        if self.phase_retain_days is not None:
            phase_days = min(self.retain_days, self.phase_retain_days)
            phase_cutoff = (current_day - timedelta(days=phase_days)).isoformat()
            for path in self.directory.glob(f'{PHASE_PREFIX}????-??-??.jsonl'):
                if path.stem[len(PHASE_PREFIX):] < phase_cutoff:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        log.warning('Unable to remove expired worker phase ledger %s', path.name)
        self._pruned_day = current_day

    def append(self, record):
        current_day = datetime.fromtimestamp(record['finished_at'], timezone.utc).date()
        day = current_day.isoformat()
        filename = f'{PHASE_PREFIX}{day}.jsonl' if record.get('kind') == 'phases' else f'{day}.jsonl'
        encoded = json.dumps(record, ensure_ascii=False, allow_nan=False).encode('utf-8') + b'\n'
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            with (self.directory / filename).open('ab+') as stream:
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
        if not timings:
            for path in sorted(self.directory.glob('????-??-??.jsonl')):
                if first_day is not None and path.stem < first_day:
                    continue
                for _, row in self._read_lines(path, 0, path.stat().st_size):
                    if row is None or row.get('kind') == 'phases':
                        continue
                    if since is None or row['finished_at'] >= since:
                        records.append(row)
            return records
        for path in sorted(self.directory.glob(f'{PHASE_PREFIX}????-??-??.jsonl')):
            day = path.stem[len(PHASE_PREFIX):]
            if first_day is not None and day < first_day:
                continue
            for _, row in self._read_lines(path, 0, path.stat().st_size):
                if row is None or row.get('kind') != 'phases':
                    continue
                if since is None or row['finished_at'] >= since:
                    records.append(row)
        return records

    def _audit_files(self, phase_first_day):
        files = []
        for path in sorted(self.directory.glob('????-??-??.jsonl')):
            try:
                files.append((path, path.stat()))
            except FileNotFoundError:
                continue
        for path in sorted(self.directory.glob(f'{PHASE_PREFIX}????-??-??.jsonl')):
            if path.stem[len(PHASE_PREFIX):] < phase_first_day:
                continue
            try:
                files.append((path, path.stat()))
            except FileNotFoundError:
                continue
        return files

    def audit(self, now_fn):
        """Read appended bytes once; retain only the audit's windows and latest runs."""
        with self._read_lock:
            now = now_fn()
            with self._lock:
                self._prune_locked(datetime.fromtimestamp(now, timezone.utc).date())
            phase_cutoff = now - 3600
            phase_first_day = datetime.fromtimestamp(phase_cutoff, timezone.utc).date().isoformat()
            files = self._audit_files(phase_first_day)
            current = {path.name: ((stat.st_dev, stat.st_ino), stat.st_size) for path, stat in files}
            clock_moved_back = self._read_at is not None and now < self._read_at
            cached = self._audit_cache
            if (not clock_moved_back and cached is not None and cached[0] == current
                    and (not self._runs or min(row['finished_at'] for row in self._runs) >= now - 86400)
                    and (not self._phases or min(row['finished_at'] for row in self._phases.values()) >= phase_cutoff)):
                self._read_at = now
                return cached[1], cached[2]
            if not clock_moved_back:
                for name in list(self._offsets):
                    if name.startswith(PHASE_PREFIX) and name[len(PHASE_PREFIX):-6] < phase_first_day:
                        del self._offsets[name]
            if (clock_moved_back
                    or any(name not in current or current[name][0] != identity
                           or current[name][1] < offset for name, (identity, offset) in self._offsets.items())):
                self._offsets.clear()
                self._latest.clear()
                self._phases.clear()
                self._runs.clear()
            self._runs = [row for row in self._runs if row['finished_at'] >= now - 86400]
            self._phases = {key: row for key, row in self._phases.items() if row['finished_at'] >= phase_cutoff}
            for path, stat in files:
                identity = stat.st_dev, stat.st_ino
                _, offset = self._offsets.get(path.name, (identity, 0))
                if offset < stat.st_size:
                    is_phase_file = path.name.startswith(PHASE_PREFIX)
                    for offset, row in self._read(path, offset, stat.st_size):
                        if row is None:
                            continue
                        if row.get('kind') == 'phases':
                            if is_phase_file and row['finished_at'] >= phase_cutoff:
                                self._phases[row['id']] = row
                        elif not is_phase_file:
                            previous = self._latest.get(row['job'])
                            if previous is None or row['finished_at'] >= previous['finished_at']:
                                self._latest[row['job']] = row
                            if row['finished_at'] >= now - 86400:
                                self._runs.append(row)
                self._offsets[path.name] = identity, offset
            self._read_at = now
            older = [row for row in self._latest.values() if row['finished_at'] < now - 86400]
            result = (*self._runs, *older), tuple(self._phases.values())
            self._audit_cache = (current, result[0], result[1])
            return result

    def _read(self, path, offset, limit):
        return self._read_lines(path, offset, limit)

    @staticmethod
    def _read_lines(path, offset, limit):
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
                    if not all(_is_finite_number(row.get(key)) for key in fields):
                        raise ValueError('Invalid worker interval')
                    if row.get('kind') == 'phases':
                        if (not isinstance(row.get('id'), str)
                                or row['finished_at'] < row['started_at']
                                or 'jobs' not in row):
                            raise ValueError('Invalid worker phases')
                        _validate_phase_summary(row)
                    elif (not isinstance(row.get('job'), str) or not isinstance(row.get('status'), str)
                            or not _is_finite_number(row.get('duration')) or row['duration'] < 0):
                        raise ValueError('Invalid worker execution')
                except (ValueError, UnicodeError):
                    log.warning('Ignoring an incomplete worker ledger record in %s', path.name)
                    row = None
                yield offset, row
