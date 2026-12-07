"""Bounded, undirected recording neighbors with group boundaries overlaid at read time.

The graph is a proposal built from indexed evidence. It does not assign groups or
turn a score into a probability of listener enjoyment.
"""
from bisect import bisect_left
from collections import defaultdict
from hashlib import sha256
import heapq
from math import gcd

from yt_playlist.core.activity import check_stopping
from yt_playlist.rec import group_similarity

MAX_CANDIDATES = 256
NEIGHBORS = 8
OTHER_GROUP_NEIGHBORS = 2


def _key_hash(key):
    return int.from_bytes(sha256(key.encode()).digest()[:8], 'big')


def _sample(bucket, key_hash, count, cursor=0):
    if count <= 0:
        return ()
    if len(bucket) <= count:
        return bucket
    start = key_hash % len(bucket)
    stride = max(1, len(bucket) // count)
    while gcd(stride, len(bucket)) != 1:
        stride += 1
    # Consecutive cursor slices partition one permutation of a posting. A
    # stable input can explore new candidates without rescoring old pairs.
    return tuple(bucket[(start + (cursor * count + offset) * stride) % len(bucket)]
                 for offset in range(count))


def _postings(rows):
    indexed = defaultdict(list)
    for index, row in enumerate(rows):
        sound = row.sound
        for kind, value in (('genre', sound.genre), ('family', sound.family), ('artist', row.artist)):
            if value:
                indexed[kind, value].append(index)
        for kind, values in (('album', row.albums), ('playlist', row.playlists)):
            for value in values:
                indexed[kind, value].append(index)
        # Direct audio Vibes can be the only shared evidence when a provider
        # supplied no genre or musical dimensions. Nearby fit buckets let
        # those recordings meet without a catalog-wide pair scan.
        for name, score, _support in row.measured_vibes:
            indexed['measured_vibe', name, max(0, min(9, int(score * 10)))].append(index)
    return indexed


def _sound_index(rows):
    ordered, positions = [], []
    for dimension in range(len(group_similarity.DIMENSIONS)):
        admitted = [index for index, row in enumerate(rows) if row.sound.support[dimension] > 0]
        admitted.sort(key=lambda index: (rows[index].sound.values[dimension], rows[index].sound.key))
        ordered.append(admitted)
        positions.append({index: place for place, index in enumerate(admitted)})
    return ordered, positions


def _candidates(rows, index, postings, sound_index, cursor=0, *, key_hashes=None):
    row = rows[index]
    key = row.sound.key
    key_hash = key_hashes[index] if key_hashes is not None else _key_hash(key)
    pool = set()
    ordered, positions = sound_index
    # Cross-style sound candidates get first claim on the bounded budget.
    for dimension, places in enumerate(positions):
        place = places.get(index)
        if place is not None:
            pool.update(ordered[dimension][max(0, place - 6):place + 7])
    for kind, value, budget in (('artist', row.artist, 32), ('genre', row.sound.genre, 40),
                                ('family', row.sound.family, 24)):
        if value:
            pool.update(_sample(postings.get((kind, value), ()), key_hash, budget, cursor))
    for kind, values, budget in (('album', row.albums, 32), ('playlist', row.playlists, 32)):
        if values:
            allowance = max(1, budget // len(values))
            for value in sorted(values, key=str):
                pool.update(_sample(postings.get((kind, value), ()), key_hash, allowance, cursor))
    if row.measured_vibes:
        allowance = max(1, 24 // len(row.measured_vibes))
        for name, score, _support in row.measured_vibes:
            bucket = max(0, min(9, int(score * 10)))
            for adjacent in (bucket - 1, bucket, bucket + 1):
                if 0 <= adjacent <= 9:
                    pool.update(_sample(postings.get(('measured_vibe', name, adjacent), ()),
                                        key_hash, allowance, cursor))
    # A small library-wide probe makes sparse or separate musical areas
    # reachable. Its low-support results remain visibly weak proposals.
    pool.update(_sample(range(len(rows)), key_hash, 8, cursor))
    pool.discard(index)
    if len(pool) <= MAX_CANDIDATES:
        return sorted(pool)
    # Fixed priority by canonical key hash prevents early database row IDs from
    # monopolizing a crowded candidate set without hashing every pair.
    if key_hashes is None:
        return heapq.nsmallest(
            MAX_CANDIDATES, pool,
            key=lambda other: ((((key_hash ^ _key_hash(rows[other].sound.key)) * 0x9E3779B97F4A7C15)
                                & 0xFFFFFFFFFFFFFFFF), rows[other].sound.key))
    return heapq.nsmallest(
        MAX_CANDIDATES, pool,
        key=lambda other: ((((key_hash ^ key_hashes[other]) * 0x9E3779B97F4A7C15)
                            & 0xFFFFFFFFFFFFFFFF), rows[other].sound.key))


class NeighborIndex:
    """Reusable bounded retrieval over one captured corpus."""

    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda row: row.sound.key)
        self.keys = [row.sound.key for row in self.rows]
        if len(set(self.keys)) != len(self.keys):
            raise ValueError('Neighbor graph requires unique canonical recordings')
        self._key_hashes = tuple(_key_hash(key) for key in self.keys)
        self.postings = _postings(self.rows)
        self.sound_index = _sound_index(self.rows)

    def candidates(self, index, cursor=0):
        return _candidates(self.rows, index, self.postings, self.sound_index, cursor,
                           key_hashes=self._key_hashes)

    def nominate(self, index, membership=None, cursor=0, scored=None):
        """Score one bounded slice and nominate relative neighbors."""
        candidates = self.candidates(index, cursor)
        scores = group_similarity.likeness_pairs(self.rows, index, candidates)
        ranked = sorted(((other, score) for other, score in zip(candidates, scores)
                         if score.support > 0),
                        key=lambda pair: (-pair[1].score, -pair[1].support, self.keys[pair[0]]))
        if scored is not None:
            scored.update(ranked)
        membership = membership or {}
        own = membership.get(self.keys[index])
        crossing = ([pair for pair in ranked if own is not None
                     and membership.get(self.keys[pair[0]]) not in (None, own)][:OTHER_GROUP_NEIGHBORS]
                    if own is not None else [])
        chosen = dict.fromkeys(other for other, _score in
                               ranked[:NEIGHBORS - len(crossing)] + crossing)
        by_other = dict(ranked)
        return {other: by_other[other] for other in chosen}, len(candidates)


def build(rows, membership=None):
    """Return a compact undirected graph in canonical-key order.

    `membership` is only a boundary hint for candidate selection. Group identity
    is not embedded in an edge, so a later membership move does not rewrite it.
    Each source inspects at most 256 candidates. Scores and support are stored as
    integer thousandths; zero-support pairs cannot assert a link, but there is
    no positive score cutoff.
    """
    indexer = NeighborIndex(rows)
    rows, keys = indexer.rows, indexer.keys
    membership = membership or {}
    selected, candidate_count = {}, 0
    for index in range(len(rows)):
        check_stopping()
        chosen, inspected = indexer.nominate(index, membership)
        candidate_count += inspected
        for other, score in chosen.items():
            # A proposal from either endpoint establishes one traversable pair.
            # The likeness function is symmetric; the unordered key prevents two
            # copies of a crossing when both endpoints nominate each other.
            pair = tuple(sorted((index, other)))
            selected[pair] = [*pair, round(score.score * 1000), round(score.support * 1000)]
    edges = [selected[pair] for pair in sorted(selected)]
    neighbors = [[] for _ in keys]
    for left, right, score, support in edges:
        neighbors[left].append([right, score, support])
        neighbors[right].append([left, score, support])
    for links in neighbors:
        links.sort(key=lambda edge: (-edge[1], -edge[2], keys[edge[0]]))
    return {'format': 2, 'keys': keys, 'edges': edges, 'neighbors': neighbors,
            'candidate_count': candidate_count}


def local_edges(indexer, source, existing_others, membership, cursors, scored=None):
    """Compare a new search slice with current links under current evidence.

    Published links are worth rescoring even when the rotating candidate cursor
    no longer encounters them. This keeps the best links across search slices
    without storing every rejected trial. The caller retains old published
    scores separately while audio is pending.
    """
    chosen, inspected = indexer.nominate(source, membership, cursors.get(source, 0), scored)
    scores = dict(chosen)
    previous = sorted(set(existing_others) - {source})
    for start in range(0, len(previous), MAX_CANDIDATES):
        check_stopping()
        batch = [other for other in previous[start:start + MAX_CANDIDATES]
                 if other not in scores and 0 <= other < len(indexer.rows)]
        for other, score in zip(batch, group_similarity.likeness_pairs(indexer.rows, source, batch)):
            if score.support > 0:
                scores[other] = score
        inspected += len(batch)
    ranked = sorted(scores.items(), key=lambda pair: (-pair[1].score, -pair[1].support,
                                                      indexer.keys[pair[0]]))
    if scored is not None:
        scored.update(ranked)
    own = membership.get(indexer.keys[source])
    crossing = ([pair for pair in ranked if own is not None
                 and membership.get(indexer.keys[pair[0]]) not in (None, own)][:OTHER_GROUP_NEIGHBORS]
                if own is not None else [])
    retained = dict.fromkeys(other for other, _score in ranked[:NEIGHBORS - len(crossing)] + crossing)
    return {other: scores[other] for other in retained}, inspected


def recording_neighbors(graph, key):
    keys = graph['keys']
    index = bisect_left(keys, key)
    if index >= len(keys) or keys[index] != key:
        return []
    return [(keys[other], score / 1000, support / 1000)
            for other, score, support in graph['neighbors'][index]]


def group_neighbors(graph, membership, group_id):
    """Derive adjacent groups from live boundary edges; store no group graph."""
    keys = graph['keys']
    strongest = {}
    for left, right, score, support in graph['edges']:
        left_group, right_group = membership.get(keys[left]), membership.get(keys[right])
        if left_group == group_id and right_group not in (None, group_id):
            other = right_group
        elif right_group == group_id and left_group not in (None, group_id):
            other = left_group
        else:
            continue
        if (score, support) > strongest.get(other, (-1, -1)):
            strongest[other] = (score, support)
    return [(other, score / 1000, support / 1000)
            for other, (score, support) in sorted(strongest.items(),
                key=lambda item: (-item[1][0], -item[1][1], str(item[0])))]
