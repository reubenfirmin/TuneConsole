"""Spend grooming capacity on large-group splits and small-group consolidation."""
from collections import defaultdict
from math import ceil
from statistics import mean, median

from yt_playlist.rec.group_fission import MIN_FORMATION


def candidates(keys, library, memberships, states, sizes, pending, slots):
    """Reserve separate work for both size tails, rotating the member inspected.

    Sizes order work; they do not establish musical likeness or a target group
    count. The ordinary changed-input and sweep slots remain independent, so
    an isolated singleton or an unsplittable large group cannot stop progress.
    """
    populated = [size for size in sizes.values() if size > 0]
    if not slots or not populated:
        return [], []
    middle = median(populated)
    groups = defaultdict(list)
    visits = {}
    for place, key in enumerate(keys):
        recording_id = library[key][0]
        group = memberships.get(key)
        if group not in sizes or recording_id in pending:
            continue
        state = states(recording_id)
        visits[place] = state[2] if state is not None else 0
        groups[group].append(place)
    for places in groups.values():
        places.sort(key=lambda place: (visits[place], keys[place]))
    large = sorted((group for group in groups if sizes.get(group, 0) > middle
                    and len(groups[group]) >= 2 * MIN_FORMATION),
                   key=lambda group: (-sizes[group], str(group)))
    # One anchor per group before another from the same group. Later turns
    # inspect its least-visited member instead of retrying the same seed.
    splits = []
    for depth in range(slots):
        for group in large:
            if depth < len(groups[group]):
                splits.append(groups[group][depth])
            if len(splits) == slots:
                break
        if len(splits) == slots:
            break
    # A join moves the whole group. Missing inputs or replacement audio make
    # an incomplete cohort ineligible; do not let it repeatedly occupy slots
    # that complete small groups can use now. Later passes reconsider it.
    small = sorted((group for group in groups if sizes.get(group, 0) <= middle
                    and len(groups[group]) == sizes[group]),
                   key=lambda group: (min(visits[place] for place in groups[group]),
                                      sizes[group], str(group)))
    joins = []
    for group in small:
        if len(groups[group]) <= slots - len(joins):
            joins.extend(groups[group])
    return splits, joins


def join(rows, group, members, sizes, links_for, scorer, *, available, occupied=()):
    """Move a whole small cohort to its best available, bounded-size region.

    Musical evidence ranks destinations, but preserving every member's current
    fit is not a precondition for balance. Missing evidence for one member cannot
    veto a useful whole-group join. Prefer destinations with room; later passes
    refine individual membership. A wholly evidence-free join still waits.
    """
    populated = [size for size in sizes.values() if size > 0]
    if not populated:
        return None
    middle = median(populated)
    target_size = max(2, ceil(mean(populated)))
    if sizes.get(group, 0) > middle:
        return None
    home = members.get(group, ())
    if not home or len(home) != sizes[group] or not set(home) <= available:
        return None
    occupied = set(occupied)
    if occupied.intersection(home):
        return None
    by_position = {place: candidate for candidate, places in members.items() for place in places}
    nominated = defaultdict(float)
    crossing = defaultdict(lambda: defaultdict(list))
    for source in home:
        for other, value in links_for(source).items():
            target = by_position.get(other)
            if target is not None and target != group and value.support > 0 and value.score > 0:
                nominated[target] = max(nominated[target], value.score * value.support)
                crossing[source][target].append((value.score * value.support, other))
    eligible = [target for target, cohort in members.items()
                if target != group and sizes.get(target, 0) > 0
                and not occupied.intersection(cohort)]
    if not eligible:
        return None
    nominated_targets = sorted((target for target in eligible if target in nominated),
                               key=lambda target: (-nominated[target], str(target)))[:16]
    room = [target for target in eligible if sizes[target] + len(home) <= target_size]
    smallest = sorted(room or eligible, key=lambda target: (sizes[target], str(target)))[:8]
    targets = list(dict.fromkeys(nominated_targets + smallest))
    evaluated = []
    for target in targets:
        cohort = members[target]
        count = min(5, len(cohort))
        sample = ([cohort[index * (len(cohort) - 1) // (count - 1)]
                   for index in range(count)] if count > 1 else cohort)
        fits = []
        for source in home:
            scores = []
            # Published crossing neighbors are stronger candidates than a
            # uniform sample of a large destination. Keep at most two of them
            # per source, so a small cohort does bounded work.
            direct = [peer for _fit, peer in sorted(crossing[source][target], reverse=True)[:2]]
            for peer in dict.fromkeys(sample + direct):
                value = scorer(rows[source], rows[peer])
                if value.support > 0:
                    scores.append(value.score * value.support)
            scores.sort(reverse=True)
            fits.append(sum(scores[:2]) / min(2, len(scores)) if scores else 0.)
        fit = sum(fits) / len(fits)
        if fit > 0:
            evaluated.append((fit, target))
    if not evaluated:
        return None
    with_room = [value for value in evaluated if sizes[value[1]] + len(home) <= target_size]
    plausible = with_room or evaluated
    return max(plausible, key=lambda value: (value[0], -sizes[value[1]], str(value[1])))[1]


def select_batch(inputs, keys, fingerprints, saved, *, after, cycle, now, batch):
    """Reserve balance and rotation slots before assigning remaining visits."""
    library, memberships, states = inputs.library, inputs.memberships, inputs.states
    start = next((place for place, key in enumerate(keys) if key > after), len(keys))
    # Balance is the dominant requirement. Reserve both size tails and process
    # their joins/splits before polishing individual membership. Perfect sound
    # coherence must not prevent a useful balance step; cyclic passes refine it.
    # Changed inputs and the rotating sweep still retain separate slots.
    sweep_slots = max(1, batch // 4) if batch > 1 else 0
    large, small = candidates(keys, library, memberships, states, inputs.sizes, inputs.pending, batch // 4)
    priority = list(dict.fromkeys(large + small))
    priority_set = set(priority)
    changed = [place for place, key in enumerate(keys)
               if (library[key][0] not in inputs.pending or place in saved) and (
                   (state := states(library[key][0])) is None
                   or place in saved or state[1] != fingerprints[key])]
    # Prefer unassigned changed recordings before refining grouped ones.
    # Queued provider work runs in separate coordinator turns and does not
    # reorder or suppress grooming; completed updates change the fingerprint
    # and receive a prompt visit on a later pass.
    changed.sort(key=lambda place: memberships.get(keys[place]) is not None)
    changed = [place for place in changed if place not in priority_set]
    changed_limit = max(0, batch - sweep_slots - len(priority))
    more_changed = len(changed) > changed_limit
    changed = changed[:changed_limit]
    chosen_set = set(priority + changed)
    periodic = []
    last = after
    periodic_budget = batch - len(chosen_set)
    if periodic_budget:
        for place in range(start, len(keys)):
            last = keys[place]
            if place not in chosen_set and (library[last][0] not in inputs.pending or place in saved):
                periodic.append(place)
            if place - start + 1 >= periodic_budget:
                break
    selected = priority + changed + periodic
    # A change outside the sweep window does not advance its watermark.
    completed = not more_changed and (start == len(keys) or last == keys[-1])
    cursor = {'after': '' if completed else last,
              'cycle': cycle + int(completed), 'at': now}
    return selected, large, small, cursor
