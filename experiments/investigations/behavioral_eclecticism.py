"""Read-only probe of listening provenance and current musical-area breadth.

This is a measurement experiment, not a serving score. A live ordinary play
confirms playback, not that the listener selected that particular track.
"""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import random
import statistics

from yt_playlist.repos.catalog_query import LIBRARY_RECORDINGS_SQL
from yt_playlist.repos import live_group_queries


def effective_count(counts):
    """The number of equally represented areas with the same Shannon entropy."""
    total = sum(counts.values())
    return math.exp(-sum((n / total) * math.log(n / total) for n in counts.values())) if total else 0.0


def area_summary(keys, scoped, links):
    keys = list(keys)
    groups = Counter(scoped[key][0] for key in keys if key in scoped and scoped[key][0] is not None)
    genres = Counter(scoped[key][1] for key in keys if key in scoped and scoped[key][1])
    mapped = sum(groups.values())
    possible = mapped * (mapped - 1) // 2
    same = sum(n * (n - 1) // 2 for n in groups.values())
    linked = 0
    weighted_distance = 0.0
    for (left, right), (likeness, _support) in links.items():
        pairs = groups[left] * groups[right]
        linked += pairs
        weighted_distance += pairs * (1 - likeness)
    return {
        'observations': len(keys), 'distinct_tracks': len(set(keys)),
        'library_scoped': sum(key in scoped for key in keys),
        'group_mapped': mapped, 'genre_known': sum(genres.values()),
        'groups': len(groups), 'genre_families': len(genres),
        'effective_groups': round(effective_count(groups), 3),
        'effective_genres': round(effective_count(genres), 3),
        'group_pairs': {'possible': possible, 'same': same, 'linked': linked,
                        'unknown': possible - same - linked,
                        'supported_mean_distance': round(weighted_distance / linked, 3) if linked else None},
    }


def transition_summary(events, scoped, links, *, maximum_gap_s):
    """Count adjacent exact plays, without skipping an intervening provenance class."""
    previous = {}
    result = defaultdict(Counter)
    distance = defaultdict(float)
    for event in events:
        account = event['account_id']
        prior = previous.get(account)
        previous[account] = event
        if prior is None or event['class'] != prior['class']:
            continue
        gap = event['played_at'] - prior['played_at']
        if not 0 <= gap <= maximum_gap_s:
            continue
        kind = event['class']
        result[kind]['adjacent'] += 1
        left = scoped.get(prior['identity_key'], (None, None))[0]
        right = scoped.get(event['identity_key'], (None, None))[0]
        if left is None or right is None:
            result[kind]['unmapped'] += 1
        elif left == right:
            result[kind]['same_group'] += 1
        elif (pair := (min(left, right), max(left, right))) in links:
            result[kind]['linked_cross_group'] += 1
            distance[kind] += 1 - links[pair][0]
        else:
            result[kind]['unknown_cross_group'] += 1
    return {kind: {**counts, 'supported_mean_distance':
                   round(distance[kind] / counts['linked_cross_group'], 3)
                   if counts['linked_cross_group'] else None}
            for kind, counts in result.items()}


def equal_sample_comparison(cohorts, scoped, links, *, size=250, draws=100):
    """Compare equal numbers of *mapped* observations with a fixed seed.

    Mapping coverage is reported separately. Sampling before mapping would give
    a higher-coverage cohort more effective observations and inflate its breadth.
    """
    result = {}
    for kind, keys in cohorts.items():
        population = sorted(key for key in keys if key in scoped and scoped[key][0] is not None)
        if len(population) < size:
            continue
        randomizer = random.Random(1238)
        trials = [area_summary(randomizer.sample(population, size), scoped, links)
                  for _ in range(draws)]
        result[kind] = {
            'mapped_observations_per_draw': size, 'draws': draws, 'seed': 1238,
            'effective_groups': {
                'median': round(statistics.median(row['effective_groups'] for row in trials), 3),
                'low': round(min(row['effective_groups'] for row in trials), 3),
                'high': round(max(row['effective_groups'] for row in trials), 3)},
            'linked_pair_share_median': round(statistics.median(
                row['group_pairs']['linked'] / row['group_pairs']['possible']
                for row in trials if row['group_pairs']['possible']), 3),
        }
    return result


def choice_audit(ledger, since, through):
    """Count retained explicit menu choices, which select contexts rather than queued songs."""
    by_format = Counter()
    missing_offer = 0
    offers = {}
    for path in ledger.paths('response'):
        row = ledger.read_path(path)
        if row.get('kind') != 'choice' or not since <= row.get('at', -1) <= through:
            continue
        identity = row['opportunity_id']
        if identity not in offers:
            offers[identity] = ledger.get('opportunity', identity)
        offer = offers[identity]
        if offer is None:
            missing_offer += 1
        else:
            by_format[offer['format']] += 1
    return {'retained_explicit_choice_responses': sum(by_format.values()) + missing_offer,
            'by_format': dict(by_format), 'missing_offer': missing_offer}


def weighted_communities(nodes, edges, *, high_degree_first=True):
    """Explore graph neighborhoods by weighted modularity, without a score cutoff."""
    neighbors = {node: {} for node in nodes}
    for (left, right), (likeness, support) in edges.items():
        if left in neighbors and right in neighbors and likeness > 0 and support > 0:
            weight = likeness * support
            neighbors[left][right] = weight
            neighbors[right][left] = weight
    degree = {node: sum(rows.values()) for node, rows in neighbors.items()}
    total_weight = sum(degree.values()) / 2
    membership = {node: node for node in nodes}
    volume = dict(degree)
    if total_weight:
        order = sorted(nodes, key=lambda node: (-degree[node] if high_degree_first else degree[node], node))
        for _ in range(50):
            changed = False
            for node in order:
                old = membership[node]
                volume[old] -= degree[node]
                contacts = Counter()
                for peer, weight in neighbors[node].items():
                    contacts[membership[peer]] += weight
                best = old
                best_gain = contacts[old] - degree[node] * volume[old] / (2 * total_weight)
                for candidate in sorted(contacts):
                    gain = contacts[candidate] - degree[node] * volume[candidate] / (2 * total_weight)
                    if gain > best_gain + 1e-12:
                        best, best_gain = candidate, gain
                membership[node] = best
                volume[best] += degree[node]
                changed |= best != old
            if not changed:
                break
    communities = defaultdict(list)
    for node, community in membership.items():
        communities[community].append(node)
    return list(communities.values()), membership


def liked_group_clusters(conn):
    """Describe where current Library likes fall on the current weighted graph."""
    definitions = {group_id: json.loads(definition)['name'] for group_id, definition in conn.execute(
        'SELECT id,current_definition FROM taste_groups WHERE current_definition IS NOT NULL')}
    likes = Counter(dict(conn.execute(f'''
        SELECT m.group_id,COUNT(DISTINCT r.identity_key)
        FROM ({LIBRARY_RECORDINGS_SQL}) l
        JOIN recordings r ON r.id=l.recording_id
        JOIN rec_feedback f ON f.item_key=r.identity_key AND f.kind='like' AND f.artist_id IS NULL
        JOIN group_members m ON m.recording_id=r.id
        WHERE m.group_id IS NOT NULL
        GROUP BY m.group_id
    ''')))
    adjacency = live_group_queries.adjacency_map(conn)
    edges = {(left, right): (likeness, support)
             for left, neighbors in adjacency.items()
             for right, likeness, support in neighbors if left < right}
    communities, membership = weighted_communities(definitions, edges)
    alternate, alternate_membership = weighted_communities(definitions, edges, high_degree_first=False)
    liked_groups = sorted(group for group in likes if group in definitions)
    liked_only, _ = weighted_communities(liked_groups, edges)
    same_pairs = {(left, right) for index, left in enumerate(liked_groups)
                  for right in liked_groups[index + 1:] if membership[left] == membership[right]}
    alternate_pairs = {(left, right) for index, left in enumerate(liked_groups)
                       for right in liked_groups[index + 1:]
                       if alternate_membership[left] == alternate_membership[right]}
    ranked = sorted(communities, key=lambda groups: (-sum(likes[group] for group in groups), min(groups)))
    rows = []
    for groups in ranked:
        count = sum(likes[group] for group in groups)
        if count:
            rows.append({'likes': count, 'groups': len(groups),
                         'liked_groups': sum(likes[group] > 0 for group in groups),
                         'top_groups': [{'name': definitions[group], 'likes': likes[group]}
                                        for group in sorted(groups, key=lambda group: (-likes[group], group))
                                        if likes[group] > 0][:8]})
    total_likes = sum(likes.values())
    return {'method': 'weighted modularity; edge weight=likeness*member-weighted support; no fixed cutoff',
            'groups': len(definitions), 'supported_edges': len(edges),
            'communities': len(communities), 'communities_with_likes': len(rows),
            'alternate_communities': len(alternate),
            'liked_only_communities': len(liked_only),
            'liked_only_top_likes': sorted((sum(likes[group] for group in groups)
                                            for groups in liked_only), reverse=True)[:8],
            'liked_pair_partition_jaccard': round(len(same_pairs & alternate_pairs) /
                                                  len(same_pairs | alternate_pairs), 3)
                                                 if same_pairs | alternate_pairs else None,
            'mapped_likes': total_likes, 'top_community_likes': [row['likes'] for row in rows[:5]],
            'top_community_share': round(rows[0]['likes'] / total_likes, 3) if rows else 0,
            'top_three_share': round(sum(row['likes'] for row in rows[:3]) / total_likes, 3)
                               if rows else 0,
            'neighborhoods': rows}


def probe(conn, *, days=365, ledger=None):
    """Aggregate existing evidence on one isolated, current-schema library."""
    scoped = {key: (group_id, family) for key, group_id, family in conn.execute(f'''
        SELECT l.identity_key,m.group_id,g.family_key
        FROM ({LIBRARY_RECORDINGS_SQL}) l
        JOIN recordings r ON r.id=l.recording_id
        LEFT JOIN group_members m ON m.recording_id=l.recording_id
        LEFT JOIN genre_catalog d ON d.key=r.effective_genre_key
        LEFT JOIN genre_catalog g ON g.key=COALESCE(d.redirect_key,d.key)
    ''')}
    adjacent = live_group_queries.adjacency_map(conn)
    links = {(min(left, right), max(left, right)): (likeness, support)
             for left, neighbors in adjacent.items()
             for right, likeness, support in neighbors if left < right}
    latest = conn.execute('SELECT MAX(played_at) FROM play_events').fetchone()[0]
    if latest is None:
        raise ValueError('No exact plays to anchor the experimental window')
    since = latest - days * 86400
    sources = defaultdict(set)
    for event_id, source in conn.execute('''
        SELECT s.event_id,s.source FROM play_event_sources s
        JOIN play_events e ON e.id=s.event_id WHERE e.played_at BETWEEN ? AND ?
    ''', (since, latest)):
        sources[event_id].add(source)
    events = []
    source_sets = Counter()
    generated_flags = Counter()
    generated_cross = Counter()
    for row in conn.execute('''
        SELECT e.id,e.account_id,e.identity_key,e.played_at,
               COALESCE(e.day,date(e.played_at,'unixepoch')) AS day,
               e.is_generated,
               (e.is_generated IS 1 OR EXISTS (
                   SELECT 1 FROM playlist_scopes p
                   WHERE p.provider_playlist_id=CASE
                       WHEN substr(e.playlist_ytm_id,1,6)='RDAMPL'
                       THEN substr(e.playlist_ytm_id,7) ELSE e.playlist_ytm_id END
                     AND (p.account_id IS NULL OR p.account_id=e.account_id)
                     AND p.origin='tuneconsole' AND p.adopted=0
               )) AS generated
        FROM play_event_subjects e WHERE e.played_at BETWEEN ? AND ?
        ORDER BY e.played_at,e.id
    ''', (since, latest)):
        row = dict(row)
        origins = sources[row['id']]
        source_sets[','.join(sorted(origins)) or '(none)'] += 1
        generated_flags[str(row['is_generated'])] += 1
        generated_cross[f"raw={row['is_generated']},derived={int(row['generated'])}"] += 1
        if row['generated']:
            kind = 'generated'
        elif 'live' in origins:
            kind = 'live_ordinary'
        elif 'local' in origins:
            kind = 'local_ordinary'
        else:
            kind = 'imported_or_unattributed_ordinary'
        events.append({**row, 'class': kind})
    cohorts = defaultdict(list)
    day_keys = defaultdict(set)
    for event in events:
        kind = event['class']
        cohorts[kind].append(event['identity_key'])
        day_keys[kind].add((event['account_id'], event['day'], event['identity_key']))
    likes = [row[0] for row in conn.execute('''
        SELECT DISTINCT item_key FROM rec_feedback
        WHERE kind='like' AND artist_id IS NULL
    ''')]
    summaries = {'current_likes': area_summary(likes, scoped, links)}
    for kind, keys in cohorts.items():
        summary = area_summary((key for _account, _day, key in day_keys[kind]), scoped, links)
        summary['exact_events'] = len(keys)
        summaries[kind] = summary
    comparison_cohorts = {'current_likes': likes}
    comparison_cohorts.update({kind: [key for _account, _day, key in rows]
                               for kind, rows in day_keys.items()})
    all_days = {(event['account_id'], event['day'], event['identity_key']) for event in events}
    summaries['all_playback'] = area_summary((key for _account, _day, key in all_days), scoped, links)
    coarse = [dict(row) for row in conn.execute('''
        SELECT source,precision,COUNT(*) observations FROM listening_observations
        WHERE day>=date(?,'unixepoch') GROUP BY source,precision ORDER BY observations DESC
    ''', (since,))]
    ratings = [dict(row) for row in conn.execute('''
        SELECT source,status,COUNT(*) actions FROM confirmed_rating_actions
        WHERE at BETWEEN ? AND ? GROUP BY source,status ORDER BY actions DESC
    ''', (since, latest))]
    return {
        'protocol': 'behavioral-eclecticism-probe-3',
        'code_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'window': {'days': days, 'since_utc': datetime.fromtimestamp(since, timezone.utc).isoformat(),
                   'through_utc': datetime.fromtimestamp(latest, timezone.utc).isoformat()},
        'scope': 'LIBRARY_RECORDINGS_SQL for group and genre placement; unscoped events retained in denominators',
        'semantics': 'Each recording is capped once per account and calendar day within each playback class. Current likes are distinct keys. Similarity is relative, not calibrated distance.',
        'audit': {'exact_events': len(events), 'source_combinations': dict(source_sets),
                  'raw_generated_flags': dict(generated_flags),
                  'generated_flag_cross': dict(generated_cross),
                  'coarse_observations': coarse, 'confirmed_rating_actions': ratings,
                  'current_likes': len(likes),
                  'retained_menu_choices': choice_audit(ledger, since, latest) if ledger else None},
        'areas': summaries,
        'equal_sample': equal_sample_comparison(comparison_cohorts, scoped, links),
        'transitions_2h': transition_summary(events, scoped, links, maximum_gap_s=7200),
        'transitions_8h': transition_summary(events, scoped, links, maximum_gap_s=28800),
    }
