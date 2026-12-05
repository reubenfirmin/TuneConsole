"""Balance oversized groups first; later grooming refines their membership."""
from dataclasses import dataclass

from yt_playlist.rec import group_names, group_similarity

MIN_FORMATION = 12


@dataclass(frozen=True)
class Fission:
    source_group: int | str
    positions: tuple[int, ...]


def propose(rows, source, group, members, *, occupied=(),
            scorer=group_similarity.likeness_pair):
    """Divide an oversized group into two similarly sized musical regions.

    Balance is the worker's dominant requirement, not perfect coherence. Choose
    a contrasting seed using available sound, Vibe and metadata evidence, then
    rank members by relative fit to the two seeds. Ambiguous members do not veto
    the split; subsequent cyclic passes can move them. Both parts must remain
    large enough for a Mix Tape. Work is linear in this group, not the catalog.
    """
    home = set(members.get(group, ()))
    occupied = set(occupied)
    if (group is None or source not in home or occupied.intersection(home)
            or len(home) < 2 * MIN_FORMATION):
        return None
    fits = {place: scorer(rows[source], rows[place]) for place in home if place != source}
    supported = [place for place, fit in fits.items() if fit.support > 0]
    if not supported:
        return None
    other = min(supported, key=lambda place: (fits[place].score, rows[place].sound.key))
    differences = {}
    for place in home - {source, other}:
        contrast = scorer(rows[other], rows[place])
        differences[place] = (fits[place].score * fits[place].support
                              - contrast.score * contrast.support)
    ordered = sorted(differences, key=lambda place: (-differences[place], rows[place].sound.key))
    return Fission(group, (source, *ordered[:len(home) // 2 - 1]))


def description(rows, proposal, *, metadata=None, existing_names=()):
    """Name a supported new cohort without storing a parent or a generation."""
    recordings = [rows[index].sound for index in proposal.positions]
    node = {'index': 0, 'parent': None, 'rows': list(range(len(recordings))), 'leaf': True}
    named = group_names.name_groups({'nodes': [node]}, recordings, metadata=metadata)[0]
    name = group_names.distinct_name(
        named, [row.key for row in recordings], metadata=metadata, taken=existing_names)
    if name is None and len(proposal.positions) >= MIN_FORMATION:
        # Real artists in the selected region can distinguish it even when no
        # artist dominates and its broad genre label is already in use.
        member_artists = list(dict.fromkeys(
            (metadata or {}).get(rows[index].sound.key, {}).get('artist')
            for index in proposal.positions))
        member_artists = [artist for artist in member_artists if artist]
        used = {existing.casefold() for existing in existing_names}
        base = named.get('base') or named['name']
        for first_index, first in enumerate(member_artists):
            for second in member_artists[first_index + 1:]:
                pair = f'{first} & {second}'
                candidate = (f'Music like {pair}' if base.casefold().startswith('mixed styles')
                             else f'{base} ({pair})')
                if candidate.casefold() not in used:
                    name = candidate
                    break
            if name is not None:
                break
    if name is None:
        return None
    named['name'] = name
    return {**named, 'rep_keys': [row.key for row in recordings], 'display': True}
