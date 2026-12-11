"""Conservative local placement proposals from the current neighbor graph.

An edge is a traversable likeness proposal, not a vote to rewrite a listener's
taste group. Placement needs independent sound-backed neighbors in one current
group and must improve on the best supported link to the current group.
"""
from dataclasses import dataclass
from hashlib import sha256
import random
import statistics

from yt_playlist.rec import group_similarity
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
