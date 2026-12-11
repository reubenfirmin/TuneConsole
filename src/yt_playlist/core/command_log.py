"""Append-only execution history. Reading a page never loads the whole file."""
import json
import logging
import os
import tempfile
import threading
from pathlib import Path

log = logging.getLogger(__name__)
MAX_BYTES = 2 * 1024 * 1024
KEEP_BYTES = 1024 * 1024


class CommandLog:
    def __init__(self, path, *, max_bytes=MAX_BYTES, keep_bytes=KEEP_BYTES):
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.keep_bytes = keep_bytes
        self.lock = threading.Lock()

    def _compact(self):
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return
        if size <= self.max_bytes:
            return
        keep = min(self.keep_bytes, size)
        with self.path.open('rb') as stream:
            stream.seek(max(0, size - keep))
            tail = stream.read()
        if size > keep:
            newline = tail.find(b'\n')
            tail = tail[newline + 1:] if newline != -1 else b''
        pending = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix='.cmdlog-', delete=False) as out:
                pending = Path(out.name)
                out.write(tail)
            os.replace(pending, self.path)
            pending = None
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    def append(self, record):
        encoded = json.dumps(record, ensure_ascii=False, allow_nan=False).encode('utf-8') + b'\n'
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open('ab+') as stream:
                end = stream.tell()
                if end:
                    stream.seek(-1, 2)
                    if stream.read(1) != b'\n':
                        stream.write(b'\n')
                stream.write(encoded)
                total = stream.tell()
            if total > self.max_bytes:
                self._compact()

    def page(self, page=0, size=20):
        page = max(0, page)
        rows, skipped = [], 0
        with self.lock:
            try:
                with self.path.open('rb') as stream:
                    for line in self._reverse_lines(stream):
                        try:
                            record = json.loads(line)
                        except (ValueError, UnicodeError):
                            log.warning('Ignoring an incomplete command history record')
                            continue
                        if not isinstance(record, dict):
                            continue
                        if skipped < page * size:
                            skipped += 1
                            continue
                        rows.append(record)
                        if len(rows) > size:
                            break
            except FileNotFoundError:
                pass
        return {'items': rows[:size], 'page': page, 'has_more': len(rows) > size}

    def recent_like_run(self, argv, recording_id, since):
        """Find a completed Like-triggered run of this script for this recording."""
        if recording_id is None:
            return False
        with self.lock:
            try:
                with self.path.open('rb') as stream:
                    for line in self._reverse_lines(stream):
                        try:
                            record = json.loads(line)
                        except (ValueError, UnicodeError):
                            continue
                        if not isinstance(record, dict):
                            continue
                        if record.get('started_at', 0) < since:
                            break
                        event = record.get('event') or {}
                        if (record.get('status') == 'finished' and record.get('argv') == argv
                                and event.get('kind') == 'like' and event.get('recording_id') == recording_id):
                            return True
            except FileNotFoundError:
                pass
        return False

    @staticmethod
    def _reverse_lines(stream):
        position, tail = stream.seek(0, 2), b''
        while position:
            length = min(position, 8192)
            position -= length
            stream.seek(position)
            pieces = (stream.read(length) + tail).split(b'\n')
            tail = pieces[0]
            yield from (line for line in reversed(pieces[1:]) if line)
        if tail:
            yield tail
