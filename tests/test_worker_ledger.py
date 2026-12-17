"""Audit history stays current without rescanning or blocking worker appends."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from yt_playlist.core.worker_ledger import WorkerLedger


def run(job, finished_at, *, duration=1):
    return dict(job=job, started_at=finished_at - duration, finished_at=finished_at,
                duration=duration, status='completed')


def observation(identity, finished_at):
    return dict(kind='phases', id=identity, started_at=finished_at - 1,
                finished_at=finished_at, jobs=[], timeline=[[1_000_000_000, 'idle', [], []]])


def test_audit_retains_latest_old_runs_and_expires_rolling_windows(tmp_path):
    ledger = WorkerLedger(tmp_path)
    now = 200_000
    old = run('old', now - 90_000)
    boundary = run('current', now - 86_400)
    latest = run('current', now)
    hour = observation('hour', now - 3600)
    recent = observation('recent', now)
    for row in [old, boundary, latest, run('old', now - 100_000),
                observation('expired', now - 3601), hour, recent]:
        ledger.append(row)

    runs, phases = ledger.audit(lambda: now)
    assert {tuple(row.items()) for row in runs} == {tuple(row.items()) for row in [old, boundary, latest]}
    assert {row['id'] for row in phases} == {'hour', 'recent'}
    runs, phases = ledger.audit(lambda: now + 1)
    assert runs == (latest, old)
    assert phases == (recent,)
    # Once the whole window expires, the last result for each job still appears.
    runs, phases = ledger.audit(lambda: now + 86_401)
    assert {row['job']: row for row in runs} == {'old': old, 'current': latest}
    assert phases == ()


def test_audit_reads_only_new_complete_lines_across_external_writers_and_days(tmp_path, monkeypatch):
    ledger = WorkerLedger(tmp_path)
    first = run('home', 86_399)
    ledger.append(first)
    decode = json.loads
    decoded = []
    def read(line):
        decoded.append(line)
        return decode(line)
    monkeypatch.setattr('yt_playlist.core.worker_ledger.json.loads', read)

    assert ledger.audit(lambda: 86_399) == ((first,), ())
    assert len(decoded) == 1
    assert ledger.audit(lambda: 86_400) == ((first,), ())
    assert len(decoded) == 1

    other_writer = WorkerLedger(tmp_path)
    second = run('home', 86_400)
    phase = observation('next-day', 86_400)
    other_writer.append(second)
    other_writer.append(phase)
    assert ledger.audit(lambda: 86_400) == ((first, second), (phase,))
    assert len(decoded) == 3
    assert WorkerLedger(tmp_path).audit(lambda: 86_400) == ((first, second), (phase,))


def test_incomplete_or_malformed_appends_do_not_hide_later_facts(tmp_path):
    ledger = WorkerLedger(tmp_path)
    first = run('home', 20)
    ledger.append(first)
    assert ledger.audit(lambda: 30) == ((first,), ())
    path, = tmp_path.iterdir()
    second = run('enrichment', 21)
    with path.open('ab') as stream:
        stream.write(json.dumps(second).encode())
    assert ledger.audit(lambda: 30) == ((first,), ())
    with path.open('ab') as stream:
        stream.write(b'\n{"job":"interrupted"')
    assert ledger.audit(lambda: 30) == ((first, second), ())
    third = run('groups', 22)
    # append repairs the interrupted tail before writing the next complete fact.
    ledger.append(third)
    ledger.append(dict(kind='phases', id='bad', started_at=23, finished_at=24, phases=[{}]))
    phase = observation('good', 25)
    ledger.append(phase)
    assert ledger.audit(lambda: 30) == ((first, second, third), (phase,))
    assert ledger.audit(lambda: 30) == ((first, second, third), (phase,))


@pytest.mark.parametrize('change', ['replace', 'truncate', 'remove'])
def test_audit_drops_facts_removed_from_retained_history(tmp_path, change):
    ledger = WorkerLedger(tmp_path)
    first = run('home', 20)
    ledger.append(first)
    assert ledger.audit(lambda: 30) == ((first,), ())
    path, = tmp_path.iterdir()
    if change == 'replace':
        replacement = tmp_path / 'replacement'
        replacement.write_bytes(b'')
        replacement.replace(path)
    elif change == 'truncate':
        path.write_bytes(b'')
    else:
        path.unlink()
    assert ledger.audit(lambda: 30) == ((), ())
    second = run('groups', 21)
    ledger.append(second)
    assert ledger.audit(lambda: 30) == ((second,), ())


def test_audit_read_does_not_hold_up_append_and_picks_it_up_next_time(tmp_path, monkeypatch):
    ledger = WorkerLedger(tmp_path)
    first, second = run('home', 20), run('groups', 21)
    ledger.append(first)
    reading, resume = Event(), Event()
    read = ledger._read
    def paused(path, offset, limit):
        reading.set()
        assert resume.wait(5)
        yield from read(path, offset, limit)
    monkeypatch.setattr(ledger, '_read', paused)

    with ThreadPoolExecutor(max_workers=2) as pool:
        history = pool.submit(ledger.audit, lambda: 30)
        try:
            assert reading.wait(2)
            # The read is still paused when the append must finish.
            pool.submit(ledger.append, second).result(timeout=2)
        finally:
            resume.set()
        assert history.result(timeout=2) == ((first,), ())
    assert ledger.audit(lambda: 30) == ((first, second), ())


def test_ledger_prunes_daily_files_older_than_three_days(tmp_path):
    ledger = WorkerLedger(tmp_path)
    # Seed 6 daily files (days 1..6); appending on day 6 keeps days 3..6 (today + 3 days) and prunes days 1..2.
    for day in range(1, 7):
        ts = day * 86_400 + 10
        ledger.append(run(f'job-{day}', ts))
    assert sorted(path.name for path in tmp_path.glob('*.jsonl')) == [
        '1970-01-04.jsonl',
        '1970-01-05.jsonl',
        '1970-01-06.jsonl',
        '1970-01-07.jsonl',
    ]


def test_phase_logs_are_split_pruned_at_one_day_and_do_not_trigger_run_rescan(tmp_path, monkeypatch):
    ledger = WorkerLedger(tmp_path)
    for day in range(1, 5):
        ts = day * 86_400 + 10
        ledger.append(run(f'job-{day}', ts))
        ledger.append(observation(f'phase-{day}', ts))
    assert sorted(path.name for path in tmp_path.glob('*.jsonl')) == [
        '1970-01-02.jsonl',
        '1970-01-03.jsonl',
        '1970-01-04.jsonl',
        '1970-01-05.jsonl',
        'phases-1970-01-04.jsonl',
        'phases-1970-01-05.jsonl',
    ]
    # Audit at day 5 + 30 min (tracks phases-1970-01-04 and phases-1970-01-05), then advance past 01:00 UTC.
    decode = json.loads
    decoded = []
    def spy(line):
        decoded.append(line)
        return decode(line)
    monkeypatch.setattr('yt_playlist.core.worker_ledger.json.loads', spy)

    day5 = 4 * 86_400
    ledger.audit(lambda: day5 + 1800)
    first_pass = len(decoded)
    assert first_pass > 0
    # After 01:01 UTC, phases-1970-01-04 ages out of the 1-hour window without rescanning run files.
    ledger.audit(lambda: day5 + 3700)
    assert len(decoded) == first_pass


def test_legacy_inline_phase_lines_are_ignored_and_split_phase_records_load(tmp_path):
    day2 = 2 * 86_400
    now = day2 + 40_000
    legacy_inline = dict(kind='phases', id='legacy-inline', started_at=now - 100, finished_at=now - 95,
                         phases=[dict(job='home', phase='read', started_at=now - 100,
                                      finished_at=now - 95, call_duration=5)])
    run_with_tricky_result = dict(run('tricky', day2 + 20), result='saw "kind": "phases" text')
    (tmp_path / '1970-01-03.jsonl').write_bytes(
        b'\n'.join(json.dumps(r).encode() for r in (legacy_inline, run_with_tricky_result)) + b'\n')
    ledger = WorkerLedger(tmp_path)
    split_phase = observation('split-ok', now - 10)
    ledger.append(split_phase)

    runs, phases = ledger.audit(lambda: now)
    assert {r['job'] for r in runs} == {'tricky'}
    assert [p['id'] for p in phases] == ['split-ok']
    assert {r['job'] for r in ledger.records()} == {'tricky'}
    assert [p['id'] for p in ledger.records(timings=True)] == ['split-ok']


def test_malformed_timeline_and_interrupted_phase_tail_are_isolated(tmp_path):
    ledger = WorkerLedger(tmp_path)
    valid = dict(kind='phases', id='ok', started_at=10, finished_at=15, jobs=['home'],
                 timeline=[[2_000_000_000, 'read', [0], []],
                           [1_000_000_000, 'finalize', [], [[0, 1_000_000_000]]],
                           [2_000_000_000, 'idle', [], []]])
    ledger.append(valid)
    phase_file = tmp_path / 'phases-1970-01-01.jsonl'
    with phase_file.open('ab') as stream:
        stream.write(b'{"kind":"phases","id":"truncated"')
    ledger.append(dict(valid, id='bad-overflow', timeline=[[6_000_000_000, 'read', [0], []]]))
    ledger.append(dict(valid, id='bad-neg', timeline=[[-1, 'read', [0], []]]))
    ledger.append(dict(valid, id='bad-job', timeline=[[5_000_000_000, 'read', [1], []]]))
    ledger.append(dict(valid, id='bad-write', timeline=[[5_000_000_000, 'finalize', [], [[0, -1]]]]))
    ledger.append(dict(valid, id='bad-compression', timeline='truncated'))
    second = observation('ok-2', 25)
    ledger.append(second)
    _, phases = ledger.audit(lambda: 30)
    assert [p['id'] for p in phases] == ['ok', 'ok-2']


def test_summary_without_transitions_is_skipped_once_and_does_not_hide_runs(tmp_path, monkeypatch):
    ledger = WorkerLedger(tmp_path)
    completed = run('catalog_work_evidence', 20)
    ledger.append(completed)
    ledger.append(dict(kind='phases', id='summary', started_at=10, finished_at=20,
                       read=8.0, finalize=2.0, jobs={}))
    assert ledger.audit(lambda: 20) == ((completed,), ())
    decode = json.loads
    decoded = []

    def read(line):
        decoded.append(line)
        return decode(line)

    monkeypatch.setattr('yt_playlist.core.worker_ledger.json.loads', read)
    fresh = observation('new', 21)
    ledger.append(fresh)
    assert ledger.audit(lambda: 21) == ((completed,), (fresh,))
    assert len(decoded) == 1
