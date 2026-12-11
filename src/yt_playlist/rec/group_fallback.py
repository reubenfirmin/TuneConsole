"""Route small flat-group Home allocations to a nearby ready group."""

from heapq import heappop, heappush

from yt_playlist.core.activity import check_stopping


def destination(source, ready, neighbors, *, maximum_hops=3):
    ready = set(ready)
    if not ready:
        return None
    return next((group for group in nearby(source, neighbors, maximum_hops=maximum_hops)
                 if group in ready), None)


def nearby(source, neighbors, *, maximum_hops=3):
    """Rank each boundary path by likeness times its evidence support.

    Yield the source first, then connected groups by strongest supported path.
    Paths are read from current recording edges; disconnected groups are absent.
    """
    pending = [(-1., -1., -1., 0, source)]
    frontier = {source: [(1., 1., 0)]}
    yielded = set()
    visited = 0
    while pending:
        _strength, negative_likeness, negative_support, hops, group = heappop(pending)
        likeness, support = -negative_likeness, -negative_support
        if (likeness, support, hops) not in frontier[group]:
            continue
        # Every extension can only weaken its path. The first visit gives
        # this group's strongest reachable connection.
        if group not in yielded:
            yielded.add(group)
            yield group
        if hops == maximum_hops:
            continue
        visited += 1
        if visited % 64 == 0:
            check_stopping()
        for other, edge_likeness, edge_support in neighbors(group) or ():
            candidate = (min(likeness, edge_likeness), min(support, edge_support), hops + 1)
            states = frontier.setdefault(other, [])
            # A stronger likeness can still carry weaker support. Keep both
            # paths until an extension or a ready destination settles them.
            if any(left >= candidate[0] and right >= candidate[1] and depth <= candidate[2]
                   for left, right, depth in states):
                continue
            states[:] = [(left, right, depth) for left, right, depth in states
                         if not (candidate[0] >= left and candidate[1] >= right and candidate[2] <= depth)]
            states.append(candidate)
            heappush(pending, (-candidate[0] * candidate[1], -candidate[0], -candidate[1], candidate[2], other))


