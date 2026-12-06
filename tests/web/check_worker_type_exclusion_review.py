"""Independent cancellation and installed interval checks for worker exclusion."""
from collections import defaultdict
from datetime import datetime
from pathlib import Path
import re
from threading import Event

from yt_playlist.core.activity import Activity
from yt_playlist.core.worker_coordinator import dispatch_finalizer, finalize
from yt_playlist.core.worker_ledger import WorkerLedger


def test_cancelled_publication_releases_its_type_for_later_read_and_write():
    work = Activity()
    queued, release = Event(), Event()
    publications, observed = [], []

    def calculate():
        publications.append(dispatch_finalizer(lambda: observed.append('cancelled write')))
        queued.set()
        assert release.wait(5)
        observed.append('first read finished')

    first = work.start_worker(calculate, worker='stories')
    try:
        assert queued.wait(5)
        assert publications[0].cancel()
        assert work.command(lambda: 'foreground remains usable') == 'foreground remains usable'
        release.set()
        first.result(5)

        def later():
            observed.append('later read')
            finalize(lambda: observed.append('later write'))
            observed.append('read resumed')

        work.worker('stories', later)()
        assert observed == ['first read finished', 'later read', 'later write', 'read resumed']
        assert publications[0].cancelled()
        assert not any(work.coordinator._worker_readers.values())
        assert not work.coordinator._worker_writers
    finally:
        release.set()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_installed_current_session_has_no_same_type_phase_overlap(record_property):
    """Read the owner's existing diagnostics; never invoke or control a worker."""
    directory = Path('/home/rfirmin/.local/share/yt-playlist/logs')
    log = (directory / 'app.log').read_text()
    starts = re.findall(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+) '
                        r'uvicorn.error INFO Started server process \[(\d+)\]', log, re.M)
    assert starts, 'Installed process identity must be established before using its observations'
    timestamp, process = starts[-1]
    started = datetime.strptime(timestamp, '%Y-%m-%d %H:%M:%S,%f').astimezone().timestamp()
    records = WorkerLedger(directory / 'worker-executions').records(timings=True, since=started)
    current = [row for row in records if row['started_at'] >= started]
    assert current, 'No phase observations from the current installed process'
    sessions = {row['id'].split(':')[0] for row in current}
    assert len(sessions) == 1, sessions
    intervals = defaultdict(lambda: defaultdict(list))
    for row in current:
        for phase in row['phases']:
            intervals[phase['job']][phase['phase']].append(
                (phase['started_at'], phase['finished_at']))
    both = {job: phases for job, phases in intervals.items()
            if phases['read'] and phases['finalize']}
    assert both, 'The observation must include actual reads and publications of the same job'
    counts = {}
    for job, phases in both.items():
        reads, writes = sorted(phases['read']), sorted(phases['finalize'])
        index = 0
        for left, right in reads:
            while index < len(writes) and writes[index][1] <= left:
                index += 1
            assert index == len(writes) or writes[index][0] >= right, (job, (left, right), writes[index])
        counts[job] = {kind: len(rows) for kind, rows in phases.items()}
    record_property('installed_process', {'pid': process, 'started_local': timestamp})
    record_property('observation', {'session': next(iter(sessions)),
        'first': min(row['started_at'] for row in current),
        'last': max(row['finished_at'] for row in current), 'snapshots': len(current),
        'same_type_overlap': False, 'jobs_with_both_phases': counts})
