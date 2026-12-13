"""Conservative local placement proposals from the current neighbor graph.

An edge is a traversable likeness proposal, not a vote to rewrite a listener's
taste group. Placement needs independent sound-backed neighbors in one current
group and must improve on the best supported link to the current group.
"""
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import random
import statistics

from yt_playlist.core.activity import check_stopping
from yt_playlist.core.worker_coordinator import checkpoint
from yt_playlist.rec import group_assignment, group_balance, group_fission, group_graph, group_neighbors, group_similarity
from yt_playlist.rec.group_similarity import LikenessScore

MOVE_MARGIN = .03
PLAUSIBLE_WINDOW = .03
SOUND_EVIDENCE = frozenset({'independent_sound', 'measured_vibe'})
GROUP_SAMPLE = 32


@dataclass(frozen=True)
class NeighborEvidence:
    group: int | str | None
    artist: int | str | None
    score: LikenessScore


@dataclass(frozen=True)
class Placement:
    group: int | str
    home_strength: float
    destination_strength: float
    distinct_artists: int


@dataclass(frozen=True)
class GroupCheck:
    accepted: bool
    reason: str
    current_fit: float | None
    destination_fit: float | None
    current_artists: int
    destination_artists: int


def propose_placements(current_group, neighbors):
    """Find musically plausible destinations from the current sparse graph.

    The weaker of two destination links from different known artists must beat
    the strongest current-group link. The margin avoids flipping a stable group
    on a tiny score change. The broader check will decide which of these local
    nominations represents the whole group well enough to allow a move.
    """
    home = 0.
    destinations = {}
    for neighbor in neighbors:
        group, artist, score = neighbor.group, neighbor.artist, neighbor.score
        if group is None or score.support <= 0:
            continue
        if group == current_group:
            home = max(home, score.score)
            continue
        if artist is None or not SOUND_EVIDENCE.intersection(score.evidence):
            continue
        artists = destinations.setdefault(group, {})
        artists[artist] = max(artists.get(artist, 0.), score.score)
    eligible = []
    for group, artists in destinations.items():
        if len(artists) < 2:
            continue
        strengths = sorted(artists.values(), reverse=True)
        conservative = strengths[1]
        if conservative > home + MOVE_MARGIN:
            eligible.append(Placement(group, home, conservative, len(artists)))
    return tuple(sorted(eligible, key=lambda item: (-item.destination_strength,
                                                   str(item.group))))


def propose_placement(current_group, neighbors, group_sizes):
    """Return a local candidate for diagnostics before the broader check."""
    eligible = propose_placements(current_group, neighbors)
    if not eligible:
        return None
    strongest = max(item.destination_strength for item in eligible)
    plausible = [item for item in eligible
                 if item.destination_strength >= strongest - PLAUSIBLE_WINDOW]
    return min(plausible, key=lambda item: (group_sizes.get(item.group, float('inf')),
                                           -item.destination_strength, str(item.group)))


def _sampled_fit(rows, source, group, members, linked, scorer, cursor):
    """Evaluate other members, never the links used to nominate this group."""
    candidates = sorted((other for other in members.get(group, ())
                         if other not in linked and other != source and _has_row(rows, other)),
                        key=lambda other: rows[other].sound.key)
    seed = int.from_bytes(sha256((rows[source].sound.key + '\0' + str(group)).encode()).digest()[:8], 'big')
    # Shuffle once per source/group, then rotate a bounded window on later
    # visits. A fixed random sample would defer the same evidence-poor pair
    # forever, even when other members already have useful sound measurements.
    random.Random(seed).shuffle(candidates)
    start = cursor * GROUP_SAMPLE % len(candidates) if candidates else 0
    sampled = (candidates[start:] + candidates[:start])[:GROUP_SAMPLE]
    by_artist = {}
    for other in sampled:
        artist = rows[other].artist
        if artist is None:
            continue
        score = scorer(rows[source], rows[other])
        if score.support <= 0 or not SOUND_EVIDENCE.intersection(score.evidence):
            continue
        by_artist[artist] = max(by_artist.get(artist, 0.), score.score)
    # A middle artist, rather than the single best member, reflects how the
    # recording fits a group while avoiding duplicate tracks by one artist.
    return (statistics.median(by_artist.values()) if len(by_artist) >= 2 else None,
            len(by_artist))


def _has_row(rows, identity):
    # Membership can outlive prepared musical input while enrichment catches up.
    # Such a peer cannot supply independent evidence for a move yet.
    try:
        rows[identity]
    except (KeyError, IndexError, TypeError):
        return False
    return True


def check_placement(rows, source, current_group, placement, members, linked, *, cursor=0,
                    scorer=group_similarity.likeness_pair):
    """Require a second bounded group comparison before a membership write.

    Missing sound coverage defers the move. A singleton has no current-group
    peers to compare; it may join only after the destination sample confirms
    the local nomination independently. The caller keeps group and graph edits
    in one transaction once this check passes.
    """
    linked = set(linked) | {source}
    target, target_artists = _sampled_fit(rows, source, placement.group, members,
                                          linked, scorer, cursor)
    if target is None:
        return GroupCheck(False, 'destination-evidence', None, None, 0, target_artists)
    if current_group is None or len(members.get(current_group, ())) <= 1:
        # With no meaningful home cohort, require the destination sample to
        # corroborate the selected graph links. Two lucky links alone must not
        # dissolve a singleton or place a previously ungrouped recording.
        accepted = target >= placement.destination_strength - MOVE_MARGIN
        return GroupCheck(accepted, 'supported-first-placement' if accepted else 'weak-group-fit',
                          None, target, 0, target_artists)
    remaining_home = any(other not in linked and _has_row(rows, other)
                         for other in members.get(current_group, ()))
    if not remaining_home:
        # A tiny group can have every peer among the already scored graph
        # links. The proposal compared its strongest such link; a separate
        # destination sample must still beat that known home reference.
        accepted = target > placement.home_strength + MOVE_MARGIN
        return GroupCheck(accepted, 'better-group' if accepted else 'current-group-fits',
                          placement.home_strength, target, 0, target_artists)
    home, home_artists = _sampled_fit(rows, source, current_group, members,
                                      linked, scorer, cursor)
    if home is None:
        return GroupCheck(False, 'current-evidence', None, target, home_artists, target_artists)
    accepted = target > home + MOVE_MARGIN
    return GroupCheck(accepted, 'better-group' if accepted else 'current-group-fits',
                      home, target, home_artists, target_artists)


def select_placement(rows, source, current_group, neighbors, group_sizes, members,
                     linked, *, cursor=0, scorer=group_similarity.likeness_pair):
    """Check each local destination, then let size break close musical ties."""
    checked = [(placement, check_placement(rows, source, current_group, placement,
                                            members, linked, cursor=cursor, scorer=scorer))
               for placement in propose_placements(current_group, neighbors)]
    supported = [(placement, check) for placement, check in checked if check.accepted]
    if not supported:
        return None
    best_fit = max(check.destination_fit for _placement, check in supported)
    plausible = [(placement, check) for placement, check in supported
                 if check.destination_fit >= best_fit - PLAUSIBLE_WINDOW]
    return min(plausible, key=lambda item: (group_sizes.get(item[0].group, float('inf')),
                                           -item[1].destination_fit,
                                           -item[0].destination_strength,
                                           str(item[0].group)))


@dataclass(frozen=True)
class GroomingInputs:
    """One snapshot of membership and the evidence available to this pass."""
    evidence: list
    library: dict
    memberships: dict
    states: Callable
    neighbors: Callable
    sizes: dict
    pending: set
    neighbors_many: Callable | None = None


class _Neighborhood:
    """Read each saved neighborhood and compute each nomination once per pass."""

    def __init__(self, inputs, index, fingerprints):
        self.inputs, self.index, self.fingerprints = inputs, index, fingerprints
        self.ids = [inputs.library[key][0] for key in index.keys]
        self.positions = {rid: place for place, rid in enumerate(self.ids)}
        self.edges, self.previous, self.votes, self.explored = {}, {}, {}, {}
        self.saved = self._saved_links()

    def prefetch(self, places):
        if self.inputs.neighbors_many is None:
            return
        missing = [self.ids[i] for i in places if self.ids[i] not in self.edges]
        if missing:
            self.edges.update(self.inputs.neighbors_many(missing))

    def _links(self, source):
        rid = self.ids[source]
        if rid not in self.edges:
            self.edges[rid] = self.inputs.neighbors(rid)
        for other, score, support in self.edges[rid]:
            if other in self.positions:
                yield self.positions[other], score, support

    def _saved_links(self):
        # Pending replacement audio may use saved links for first membership.
        unassigned = [i for i, key in enumerate(self.index.keys)
                      if self.ids[i] in self.inputs.pending and self.inputs.memberships.get(key) is None]
        self.prefetch(unassigned)
        saved = {}
        for place in unassigned:
            links = {other: LikenessScore(value, support, ('saved_neighbor',))
                     for other, value, support in self._links(place) if support > 0}
            if links:
                saved[place] = links
        return saved

    def incident(self, source):
        if source not in self.previous:
            self.previous[source] = [other for other, _, _ in self._links(source)]
        return self.previous[source]

    def nominate(self, source):
        if source in self.saved:
            return self.saved[source]
        if source not in self.votes:
            state = self.inputs.states(self.ids[source])
            digest = self.fingerprints[self.index.keys[source]]
            cursor = state[2] if state is not None and state[1] == digest else 0
            explored = {}
            votes, _inspected = group_neighbors.local_edges(
                self.index, source, self.incident(source), self.inputs.memberships, {source: cursor}, explored)
            self.votes[source] = {i: value for i, value in votes.items() if self.ids[i] not in self.inputs.pending}
            self.explored[source] = {i: value for i, value in explored.items() if self.ids[i] not in self.inputs.pending}
        return self.votes[source]

    def crossing_candidates(self, source):
        self.nominate(source)
        return self.explored[source]


def plan_batch(inputs, *, after, cycle, now, batch=group_graph.GROOM_BATCH, existing_names=(),
               metadata=None, diagnostics=None):
    """Propose a complete, publishable sweep without writing storage."""
    library, memberships, states = inputs.library, inputs.memberships, inputs.states
    sizes, pending = inputs.sizes, inputs.pending
    index = group_neighbors.NeighborIndex(inputs.evidence)
    fingerprints = group_graph._fingerprints(inputs.evidence)
    positions = {key: place for place, key in enumerate(index.keys)}
    neighbors = _Neighborhood(inputs, index, fingerprints)
    selected, large, small, progress = group_balance.select_batch(
        inputs, index.keys, fingerprints, neighbors.saved, after=after, cycle=cycle, now=now, batch=batch)
    neighbors.prefetch(selected)
    # Pending replacement audio contributes to size pressure but cannot replace saved links.
    members = defaultdict(list)
    for place, key in enumerate(index.keys):
        if (group := memberships.get(key)) is not None and library[key][0] not in pending:
            members[group].append(place)
    diagnostics = diagnostics if diagnostics is not None else defaultdict(int)
    score = group_similarity.likeness_pair

    initial, formations = group_assignment.plan(
        index.rows, selected, memberships, neighbors.nominate, sizes=sizes,
        metadata=metadata, existing_names=existing_names, scorer=score)
    edges, updates, moves = [], [], []
    fissions = [(None, cohort, description, None) for cohort, description in formations]
    claimed = {positions[key] for cohort, _description in formations for key in cohort}
    joined = {}
    available = set(selected)
    for group in dict.fromkeys(memberships.get(index.keys[source]) for source in small):
        checkpoint()
        diagnostics['join_attempts'] += 1
        destination = group_balance.join(
            index.rows, group, members, sizes, neighbors.crossing_candidates, score,
            available=available, occupied=claimed)
        if destination is not None:
            diagnostics['joined_groups'] += 1
            for place in members[group]:
                joined[place] = destination
            claimed.update(members[group])
            claimed.update(members[destination])
    splits = 0
    names = set(existing_names)
    names.update(description['name'] for _cohort, description in formations)
    for source in large:
        check_stopping()
        checkpoint()
        old_group = memberships[index.keys[source]]
        if splits >= 2:
            break
        if claimed.intersection(members[old_group]):
            continue
        diagnostics['split_attempts'] += 1
        proposal = group_fission.propose(index.rows, source, old_group, members,
                                         occupied=claimed, scorer=score)
        if proposal is None:
            continue
        diagnostics['supported_splits'] += 1
        description = group_fission.description(
            index.rows, proposal, metadata=metadata, existing_names=names)
        if description is None:
            diagnostics['unnamed_splits'] += 1
            continue
        names.add(description['name'])
        cohort = tuple(index.keys[place] for place in proposal.positions)
        fissions.append((old_group, cohort, description, proposal))
        splits += 1
        # Both halves belong to this balance step. Do not split the old full
        # cohort again or make simultaneous individual moves from either half.
        claimed.update(members[old_group])
    for source in selected:
        check_stopping()
        checkpoint()
        key = index.keys[source]
        recording_id = library[key][0]
        state = states(recording_id)
        old_group, old_digest, old_cursor = state if state is not None else (None, None, 0)
        digest = fingerprints[key]
        cursor = old_cursor if old_digest == digest else 0
        if recording_id in pending:
            if source in initial:
                destination = initial[source]
                moves.append((key, None, destination, None))
                updates.append((recording_id, old_group, destination, old_digest, old_cursor))
            continue
        chosen = {other: score for other, score in neighbors.nominate(source).items()
                  if library[index.keys[other]][0] not in pending}
        # An edge remains traversable while either endpoint nominates it.
        for other in neighbors.incident(source):
            if (library[index.keys[other]][0] not in pending
                    and other not in chosen and source in neighbors.nominate(other)):
                chosen[other] = neighbors.nominate(other)[source]
        rows = tuple(group_graph._edge_row(key, index.keys[other], round(score.score * 1000),
                                          round(score.support * 1000), library, fingerprints, now)
                     for other, score in chosen.items())
        edges.append((recording_id, rows))
        destination = old_group
        if source in joined:
            destination = joined[source]
            moves.append((key, old_group, destination, 'small-group-consolidation'))
        elif source in initial:
            destination = initial[source]
            moves.append((key, None, destination, None))
        elif source not in claimed and old_group is not None and recording_id not in pending and not any(
                library[index.keys[other]][0] in pending for other in chosen):
            observed = [NeighborEvidence(memberships.get(index.keys[other]), index.rows[other].artist, vote)
                        for other, vote in chosen.items()]
            selected_move = select_placement(index.rows, source, memberships.get(key), observed,
                                             sizes, members, chosen, cursor=cursor, scorer=score)
            if selected_move is not None:
                destination = selected_move[0].group
                moves.append((key, old_group, destination, selected_move[1]))
                claimed.add(source)
        updates.append((recording_id, old_group, destination, digest, cursor + 1))

    return edges, updates, progress, moves, fissions
