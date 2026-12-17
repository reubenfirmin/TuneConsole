"""Sum the coordinator's measured states in the visible hour."""


def hourly_phases(observations, *, now):
    totals = dict(idle=0, read=0, finalize=0)
    jobs = {}
    # A file append can succeed before reporting a failure to its caller.
    for row in {row['id']: row for row in observations}.values():
        if row['finished_at'] <= now - 3600 or row['started_at'] >= now:
            continue
        names = row['jobs']
        end = round((now - row['started_at']) * 1e9)
        cutoff = end - 3_600_000_000_000
        offset = 0
        for duration, state, readers, writers in row['timeline']:
            start, offset = offset, offset + duration
            visible = min(offset, end) - max(start, cutoff)
            if visible <= 0:
                continue
            totals[state] += visible
            for index in readers:
                job = jobs.setdefault(names[index], dict(read=0, finalize=0, max_finalize=None))
                job['read'] += visible
            for index, elapsed in writers:
                job = jobs.setdefault(names[index], dict(read=0, finalize=0, max_finalize=None))
                job['finalize'] += visible
                job['max_finalize'] = max(job['max_finalize'] or 0, elapsed / 1e9)
    for job in jobs.values():
        job['read'] /= 1e9
        job['finalize'] /= 1e9
        total = job['read'] + job['finalize']
        job['finalize_percent'] = job['finalize'] / total * 100
        job['read_percent'] = 100 - job['finalize_percent']
    bars = [dict(key=key, label=key.capitalize(), seconds=ns / 1e9, percent=ns / 36e9)
            for key, ns in totals.items()]
    return bars, jobs
