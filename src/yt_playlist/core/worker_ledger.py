"""One append-only worker ledger, rotated by UTC completion date."""
import json
import logging
import math
import threading
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)


class WorkerLedger:
    def __init__(self, directory):
        self.directory = Path(directory)
        self._lock = threading.Lock()

    def append(self, record):
        day = datetime.fromtimestamp(record['finished_at'], timezone.utc).date().isoformat()
        encoded = json.dumps(record, ensure_ascii=False, allow_nan=False).encode('utf-8') + b'\n'
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            with (self.directory / f'{day}.jsonl').open('ab+') as stream:
                if stream.tell():
                    stream.seek(-1, 2)
                    if stream.read(1) != b'\n':
                        stream.write(b'\n')
                stream.write(encoded)

    def records(self, *, timings=False, since=None):
        """Read run or phase facts; an interrupted line cannot hide later records."""
        first_day = datetime.fromtimestamp(since, timezone.utc).date().isoformat() if since is not None else None
        with self._lock:
            records = []
            for path in sorted(self.directory.glob('????-??-??.jsonl')):
                if first_day is not None and path.stem < first_day:
                    continue
                with path.open('rb') as stream:
                    for line in stream:
                        try:
                            row = json.loads(line)
                            if isinstance(row, dict) and row.get('kind') == 'phases':
                                if not timings:
                                    continue
                                if (not isinstance(row.get('id'), str)
                                        or not all(isinstance(row.get(key), (int, float)) and math.isfinite(row[key])
                                                   for key in ('started_at', 'finished_at'))
                                        or row['finished_at'] < row['started_at']
                                        or not isinstance(row.get('phases'), list)):
                                    raise ValueError('Invalid worker phases')
                                for phase in row['phases']:
                                    if (not isinstance(phase, dict) or not isinstance(phase.get('job'), str)
                                            or phase.get('phase') not in {'read', 'finalize'}
                                            or not all(isinstance(phase.get(key), (int, float)) and math.isfinite(phase[key])
                                                       for key in ('started_at', 'finished_at', 'call_duration'))
                                            or not row['started_at'] <= phase['started_at'] <= phase['finished_at'] <= row['finished_at']
                                            or phase['call_duration'] < 0):
                                        raise ValueError('Invalid worker phase interval')
                                records.append(row)
                                continue
                            if timings:
                                continue
                            if (not isinstance(row, dict) or not isinstance(row.get('job'), str)
                                    or not isinstance(row.get('status'), str)
                                    or not all(isinstance(row.get(key), (int, float)) and math.isfinite(row[key])
                                               for key in ('started_at', 'finished_at', 'duration'))
                                    or row['duration'] < 0):
                                raise ValueError('Invalid worker execution')
                        except (ValueError, UnicodeError):
                            log.warning('Ignoring an incomplete worker ledger record in %s', path.name)
                            continue
                        records.append(row)
            return records
