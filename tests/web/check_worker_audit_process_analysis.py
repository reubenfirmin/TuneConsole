"""Read-only stack sampling during ordinary installed Worker jobs requests."""
from collections import Counter
from contextlib import contextmanager
import json
from pathlib import Path
from threading import Event, Thread
from time import perf_counter

import httpx
import pytest


def test_installed_worker_audit_request_stacks():
    import _remote_debugging

    output = Path('build/test-reports/dev-2180-installed-stacks.json')
    output.parent.mkdir(parents=True, exist_ok=True)
    evidence = {'scope': 'Read-only process sampling and ordinary HTTP GETs', 'requests': []}
    listeners = set()
    for name in ('tcp', 'tcp6'):
        for row in Path('/proc/net', name).read_text().splitlines()[1:]:
            fields = row.split()
            if fields[1].endswith(':223D') and fields[3] == '0A':
                listeners.add('socket:[' + fields[9] + ']')
    processes = []
    for process in Path('/proc').glob('[0-9]*'):
        try:
            if any(str(fd.readlink()) in listeners for fd in (process / 'fd').iterdir()):
                processes.append(int(process.name))
        except (PermissionError, FileNotFoundError, ProcessLookupError):
            continue
    assert len(processes) == 1, processes
    evidence['pid'] = processes[0]
    try:
        unwinder = _remote_debugging.RemoteUnwinder(processes[0], all_threads=True)
        unwinder.get_stack_trace()
    except (PermissionError, OSError, RuntimeError) as error:
        evidence['sampling_error'] = type(error).__name__ + ': ' + str(error)
        output.write_text(json.dumps(evidence, indent=2))
        raise

    @contextmanager
    def sampled(row):
        stopping = Event()
        counts, examples = Counter(), {}
        failures = Counter()

        def collect():
            while not stopping.is_set():
                try:
                    for thread in unwinder.get_stack_trace():
                        frames = thread.frame_info
                        if not any('/yt_playlist/' in frame.filename for frame in frames):
                            continue
                        key = tuple((frame.filename, frame.lineno, frame.funcname) for frame in frames)
                        counts[key] += 1
                        examples[key] = thread.thread_id
                except (OSError, RuntimeError, UnicodeError) as error:
                    failures[type(error).__name__] += 1
                stopping.wait(.05)

        collector = Thread(target=collect, name='installed-audit-stack-reader', daemon=True)
        collector.start()
        try:
            yield
        finally:
            stopping.set()
            collector.join(5)
            assert not collector.is_alive()
            row['sampling_errors'] = dict(failures)
            row['stacks'] = [{'samples': count, 'thread': examples[key], 'frames': key}
                             for key, count in counts.most_common()]

    try:
        with httpx.Client(base_url='http://127.0.0.1:8765', timeout=30) as client:
            for visit in range(2):
                row = {'visit': visit + 1}
                evidence['requests'].append(row)
                with sampled(row):
                    started = perf_counter()
                    response = client.get('/worker-audit', headers={'Accept': 'text/html'})
                    row.update(seconds=perf_counter() - started, status=response.status_code,
                               bytes=len(response.content))
                print(json.dumps({key: value for key, value in row.items() if key != 'stacks'}), flush=True)
                assert response.status_code == 200
                assert 'data-worker-job=' in response.text
                assert row['stacks'], 'The sampler did not capture application frames'
    finally:
        output.write_text(json.dumps(evidence, indent=2))
