"""First membership from saved musical evidence, before conservative group moves."""
from collections import defaultdict
from heapq import heappop, heappush

from yt_playlist.core.activity import check_stopping
from yt_playlist.rec import group_names, group_similarity


def plan(rows, selected, memberships, links_for, *, sizes, metadata=None, existing_names=(),
         scorer=group_similarity.likeness_pair):
    """Place selected unassigned songs through supported likeness.

    Moving an established member needs independent evidence of an improvement.
    A first assignment has no home to improve on: even artist, album or metadata
    links are useful. Prefer the strongest supported route to an existing group.
    Search only the selected unassigned songs, keeping work inside this batch.
    A disconnected component compares relative fit with existing groups. If
    none fits on any evidence, a measured component can start its own group.
    An evidence-free track waits for enrichment and listening while remaining
    discoverable. A group boundary must never be inferred from a zero-score tie.
    """
    candidates = {source for source in selected if memberships.get(rows[source].sound.key) is None}
    adjacency = defaultdict(dict)
    frontier = []
    for source in sorted(candidates):
        check_stopping()
        for other, score in links_for(source).items():
            if score.support <= 0 or score.score <= 0:
                continue
            strength = score.score * score.support
            if other in candidates:
                adjacency[source][other] = strength
                adjacency[other][source] = strength
            elif (group := memberships.get(rows[other].sound.key)) is not None:
                heappush(frontier, (-strength, sizes.get(group, 0), group, source))

    # A path is only as strong as its weakest link. Taking the strongest route
    # first avoids assigning an entire connected region to its first seen group.
    assigned = {}
    while frontier:
        negative, size, group, source = heappop(frontier)
        if source in assigned:
            continue
        assigned[source] = group
        for other, strength in adjacency[source].items():
            if other not in assigned:
                heappush(frontier, (-min(-negative, strength), size, group, other))

    remaining = candidates - assigned.keys()
    groups = defaultdict(list)
    for place, row in enumerate(rows):
        group = memberships.get(row.sound.key)
        if group is not None and sizes.get(group, 0):
            groups[group].append(place)
    names = set(existing_names)
    formations = []
    while remaining:
        check_stopping()
        component, waiting = set(), [min(remaining)]
        while waiting:
            source = waiting.pop()
            if source in component:
                continue
            component.add(source)
            waiting.extend(other for other in adjacency[source] if other in remaining - component)
        remaining.difference_update(component)
        if groups:
            # Three spread representatives keep the comparison bounded while
            # allowing a group to contain more than one musical pocket.
            scored = []
            for group, peers in groups.items():
                sample = dict.fromkeys((peers[0], peers[len(peers) // 2], peers[-1]))
                fits = []
                for source in component:
                    comparisons = [scorer(rows[source], rows[peer]) for peer in sample]
                    fits.append(max((value.score * value.support for value in comparisons),
                                    default=0.))
                scored.append((min(fits), sum(fits) / len(fits),
                               -sizes[group], str(group), group))
            if scored and max(value[0] for value in scored) > 0:
                destination = max(scored)[-1]
                assigned.update((source, destination) for source in component)
                continue
        if not any(adjacency[source] for source in component) and not any(
                any(rows[source].sound.support) or rows[source].measured_vibes
                for source in component):
            # Metadata with no supported link is insufficient to name a taste
            # cluster. The rotating sweep revisits it after enrichment.
            continue
        recordings = [rows[source].sound for source in sorted(component)]
        node = {'index': 0, 'parent': None, 'rows': list(range(len(recordings))), 'leaf': True}
        description = group_names.name_groups({'nodes': [node]}, recordings, metadata=metadata)[0]
        keys = [row.key for row in recordings]
        name = group_names.distinct_name(description, keys, metadata=metadata, taken=names)
        if name is None:
            # A measured but isolated recording can seed a genuine new region.
            name = description['name']
        description.update(name=name, rep_keys=keys[:6], display=True)
        names.add(name)
        formations.append((tuple(keys), description))
    return assigned, formations
