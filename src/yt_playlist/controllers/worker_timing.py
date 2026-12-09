"""Hourly worker time, measured per phase and clipped to one shared window."""


def _union(intervals):
    end, total = float('-inf'), 0.
    for start, finish in sorted(intervals):
        total += max(0., finish - max(start, end))
        end = max(end, finish)
    return total


def _clip_scale(span, cutoff, now):
    if not span:
        return 0.
    raw_start, raw_end = span
    start, end = max(cutoff, raw_start), min(now, raw_end)
    if end <= start:
        return 0.
    if start == raw_start and end == raw_end:
        return 1.
    return (end - start) / (raw_end - raw_start)


def hourly_phases(observations, *, now):
    """Partition wall time, with finalize first; each job counts its own work."""
    cutoff = now - 3600
    coverage, intervals, jobs = [], {'read': [], 'finalize': []}, {}
    summary_read, summary_finalize = 0., 0.
    # An interrupted append may have succeeded before reporting a file error.
    observations = {row['id']: row for row in observations}.values()
    for observation in observations:
        obs_start, obs_end = observation['started_at'], observation['finished_at']
        start, end = max(cutoff, obs_start), min(now, obs_end)
        if end <= start:
            continue
        coverage.append((start, end))
        if 'jobs' in observation:
            fallback_span = (obs_start, obs_end)
            if observation['read'] > 0:
                summary_read += observation['read'] * _clip_scale(
                    observation.get('read_span') or fallback_span, cutoff, now)
            if observation['finalize'] > 0:
                summary_finalize += observation['finalize'] * _clip_scale(
                    observation.get('finalize_span') or fallback_span, cutoff, now)
            for job_name, stats in observation['jobs'].items():
                read_scale = (_clip_scale(stats.get('read_span') or fallback_span, cutoff, now)
                              if stats['read'] > 0 else 0.)
                fin_scale = (_clip_scale(stats.get('finalize_span') or fallback_span, cutoff, now)
                             if stats['finalize'] > 0 else 0.)
                if read_scale <= 0 and fin_scale <= 0:
                    continue
                job = jobs.setdefault(job_name, dict(read=0., finalize=0., max_finalize=None))
                job['read'] += stats['read'] * read_scale
                job['finalize'] += stats['finalize'] * fin_scale
                if fin_scale > 0 and stats.get('max_finalize') is not None:
                    job['max_finalize'] = max(job['max_finalize'] or 0., stats['max_finalize'])
            continue
        for phase in observation['phases']:
            p_start, p_end = max(cutoff, phase['started_at']), min(now, phase['finished_at'])
            if p_end <= p_start:
                continue
            kind = phase['phase']
            intervals[kind].append((p_start, p_end))
            job = jobs.setdefault(phase['job'], dict(read=0., finalize=0., max_finalize=None))
            job[kind] += p_end - p_start
            if kind == 'finalize':
                job['max_finalize'] = max(job['max_finalize'] or 0., phase['call_duration'])
    for job in jobs.values():
        total = job['read'] + job['finalize']
        job['finalize_percent'] = job['finalize'] / total * 100
        job['read_percent'] = 100 - job['finalize_percent']
    covered = _union(coverage)
    raw_busy = _union(intervals['read'] + intervals['finalize'])
    raw_finalize = _union(intervals['finalize'])
    busy = min(covered, raw_busy + summary_read + summary_finalize)
    finalizing = min(busy, raw_finalize + summary_finalize)
    totals = dict(idle=max(0., covered - busy),
                  read=max(0., busy - finalizing), finalize=finalizing)
    bars = [dict(key=key, label=key.capitalize(), seconds=seconds, percent=seconds / 36)
            for key, seconds in totals.items()]
    return bars, jobs
