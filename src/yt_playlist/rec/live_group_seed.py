"""Bootstrap one flat current partition from the first supported Library corpus."""
from collections import defaultdict

from yt_playlist.core.activity import check_stopping
from yt_playlist.rec import group_discovery, group_names
from yt_playlist.repos import live_group_queries


def plan(evidence, *, metadata=None):
    """Use the existing bounded initial cut, retaining only its terminal groups.

    The discovery tree is a temporary way to find initial likeness regions. No
    parent, membership generation, or score cutoff is stored in the live graph.
    Later grooming may move members and form new groups as evidence improves.
    """
    evidence = sorted(evidence, key=lambda row: row.sound.key)
    if not evidence:
        return []
    recordings = [row.sound for row in evidence]
    result = group_discovery.discover(recordings)
    if not result['nodes']:
        return []
    names = group_names.name_groups(result, recordings, metadata=metadata)
    leaf_by_row = {row: node['index'] for node in result['nodes'] if node['leaf']
                   for row in node['rows']}
    links = defaultdict(list)
    for left, right, weight, support in result['edges']:
        if leaf_by_row.get(left) == leaf_by_row.get(right):
            links[left].append((weight, support))
            links[right].append((weight, support))
    prepared = []
    used_names = set()
    for node in result['nodes']:
        check_stopping()
        if not node['leaf']:
            continue
        # Representatives are supported central members of the sparse cut;
        # this costs one pass over its existing edges, never all member pairs.
        def rank(index):
            scores = links[index]
            return (-len(scores), -sum(score for score, _support in scores) / len(scores)
                    if scores else 0., recordings[index].key)

        representatives = [recordings[index].key for index in sorted(node['rows'], key=rank)[:6]]
        description = {**names[node['index']], 'rep_keys': representatives, 'display': True}
        name = group_names.distinct_name(
            description, [recordings[index].key for index in node['rows']],
            metadata=metadata, taken=used_names)
        if name is None:
            # Leave an indistinguishable initial region open to later evidence
            # instead of publishing a misleading duplicate or numbered label.
            continue
        description['name'] = name
        used_names.add(description['name'].casefold())
        prepared.append((description, tuple(recordings[index].key for index in node['rows'])))
    return prepared


def publish(conn, prepared, library, now):
    """Install a first partition in the caller's transaction, once only."""
    return live_group_queries.publish_initial(conn, prepared, library, now)
