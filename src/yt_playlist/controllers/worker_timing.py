"""Hourly worker time, measured per phase and clipped to one shared window."""


def _union(intervals):
    end, total = float('-inf'), 0.
    for start, finish in sorted(intervals):
        total += max(0., finish - max(start, end))
        end = max(end, finish)
    return total


def hourly_phases(observations, *, now):
    """Partition wall time, with finalize first; each job counts its own work."""
    cutoff = now - 3600
    coverage, intervals, jobs = [], {'read': [], 'finalize': []}, {}
    # An interrupted append may have succeeded before reporting a file error.
    observations = {row['id']: row for row in observations}.values()
    for observation in observations:
        start, end = max(cutoff, observation['started_at']), min(now, observation['finished_at'])
        if end <= start:
            continue
        coverage.append((start, end))
        for phase in observation['phases']:
            start, end = max(cutoff, phase['started_at']), min(now, phase['finished_at'])
            if end <= start:
                continue
            kind = phase['phase']
            intervals[kind].append((start, end))
            job = jobs.setdefault(phase['job'], dict(read=0., finalize=0., max_finalize=None))
            job[kind] += end - start
            if kind == 'finalize':
                job['max_finalize'] = max(job['max_finalize'] or 0., phase['call_duration'])
    for job in jobs.values():
        total = job['read'] + job['finalize']
        job['finalize_percent'] = job['finalize'] / total * 100
        job['read_percent'] = 100 - job['finalize_percent']
    busy = _union(intervals['read'] + intervals['finalize'])
    finalizing = _union(intervals['finalize'])
    totals = dict(idle=max(0., _union(coverage) - busy),
                  read=busy - finalizing, finalize=finalizing)
    bars = [dict(key=key, label=key.capitalize(), seconds=seconds, percent=seconds / 36)
            for key, seconds in totals.items()]
    return bars, jobs
