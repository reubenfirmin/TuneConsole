"""Musical descriptions for current likeness groups."""
from collections import Counter, defaultdict, deque
from math import ceil
import re

import numpy as np

from yt_playlist.rec.group_similarity import DIMENSIONS
from yt_playlist.util import genre_catalog

POLICY = 'supported-contrasting-names-5'
TRAITS = (('instrumental', 'Instrumental', 'Vocal'), ('groove', 'Danceable', None),
          ('relaxed', 'Relaxed', 'Driving'), ('acoustic', 'Acoustic', None),
          ('density', 'Dense', 'Spacious'), ('aggression', 'Aggressive', 'Gentle'),
          ('happiness', 'Bright', None), ('sadness', 'Melancholic', None))


def _family(name):
    record = genre_catalog.catalog()[0].get(genre_catalog.normalize(
        genre_catalog.canonical_name(name)))
    return record['family'] if record else None


def name_groups(result, recordings, *, previous=(), metadata=None):
    metadata = metadata or {}
    labels = genre_catalog.family_labels()
    prior = {item['group_id']: item for item in previous}
    names = {}
    for node in result['nodes']:
        members = [recordings[i] for i in node['rows']]
        genres = Counter(r.genre for r in members if r.genre)
        families = Counter(r.family for r in members if r.family)
        old = prior.get(node.get('group_id'), {})
        base = 'Mixed styles'
        # Missing tags are unknown evidence, not a vote against the name that
        # was supported when this stable group was last described.
        old_base = old.get('base') or old.get('name')
        if (old_base and not old_base.casefold().startswith('mixed styles')
                and not re.search(r' \d+$', old_base)):
            base = old_base
        minimum_known = 1 if len(members) <= 2 else max(2, ceil(.25 * len(members)))
        for counts, label_map in ((families, labels), (genres, {})):
            known = sum(counts.values())
            if known < minimum_known:
                continue
            leaders = counts.most_common(2)
            if leaders[0][1] >= .55 * known:
                value = leaders[0][0]
                base = label_map.get(value, value)
            elif (len(leaders) == 2 and leaders[0][1] + leaders[1][1] >= .6 * known
                  and leaders[1][1] >= max(2, .2 * known)
                  and leaders[0][1] + leaders[1][1] >= .3 * len(members)):
                first, second = (label_map.get(value, value) for value, _count in leaders)
                if not (genre_catalog.is_subgenre(first, second)
                        or genre_catalog.is_subgenre(second, first)
                        or (_family(first) and _family(first) == _family(second))):
                    base = f'{first} / {second}'
        traits = []
        medians = {}
        for dimension, high, low in TRAITS:
            dim = DIMENSIONS.index(dimension)
            measured = [r.values[dim] for r in members if r.support[dim] >= .3]
            if len(measured) < max(3, .6 * len(members)):
                continue
            median = float(np.median(measured))
            medians[dimension] = median
            retaining_high = old.get('name') == f'{high} {base.lower()}'
            retaining_low = low and old.get('name') == f'{low} {base.lower()}'
            for text, matches in ((high, lambda value: value >= (.60 if retaining_high else .65)),
                                  (low, lambda value: value <= (.40 if retaining_low else .35))):
                if text and sum(matches(value) for value in measured) >= .6 * len(members):
                    traits.append((dimension, text))
        retained = next((f'{text} {base.lower()}' for _dim, text in traits
                         if old.get('name') == f'{text} {base.lower()}'), None)
        artists = Counter(metadata.get(r.key, {}).get('artist') for r in members)
        artists.pop(None, None)
        artists.pop('', None)
        names[node['index']] = {'name': retained or base, 'base': base, 'traits': traits, 'medians': medians,
            'subtitle': ', '.join(name for name, _count in artists.most_common(3)),
            'genres': genres.most_common(4), 'families': families.most_common(4), 'display': True,
            'naming_policy': POLICY}
    siblings = {}
    for node in result['nodes']:
        siblings.setdefault(node['parent'], []).append(node['index'])
    for indices in siblings.values():
        for index in indices:
            item = names[index]
            collisions = [names[other] for other in indices if other != index and names[other]['base'] == item['base']]
            if not collisions:
                continue
            preferred = item['name']
            item['name'] = item['base']
            candidates = sorted(item['traits'], key=lambda trait: f'{trait[1]} {item["base"].lower()}' != preferred)
            for dimension, descriptor in candidates:
                retaining = f'{descriptor} {item["base"].lower()}' == preferred
                if all(dimension in other['medians'] and abs(item['medians'][dimension] - other['medians'][dimension]) >= (.15 if retaining else .2)
                       for other in collisions):
                    item['name'] = f"{descriptor} {item['base'].lower()}"
                    break
        counts = Counter(names[index]['name'].casefold() for index in indices)
        for index in indices:
            if counts[names[index]['name'].casefold()] > 1:
                names[index]['display'] = False
    if (result['nodes'] and not result['nodes'][0]['leaf'] and
            len(names[0]['families']) > 1):
        names[0].update(name='Your musical interests', display=False)
    return names


def distinct_name(description, keys, *, metadata=None, taken=(), previous=None):
    """Choose a supported, globally distinct label or defer naming the group.

    A new number would distinguish database rows without explaining the music.
    Sound traits come from measured group members; artist cues come from
    current catalog facts. A split with no such cue waits for more evidence.
    """
    used = {name.casefold() for name in taken}
    return next((name for name in _name_candidates(description, keys, metadata=metadata, previous=previous)
                 if name.casefold() not in used), None)


def _name_candidates(description, keys, *, metadata=None, previous=None):
    """Supported descriptions shared by new groups and live collision repair."""
    metadata = metadata or {}
    base = description.get('base') or description['name']
    generic = base.casefold().startswith('mixed styles')
    candidates = [] if generic else [description['name']]
    if not generic:
        candidates.extend(f'{trait} {base.lower()}'
                          for _dimension, trait in description.get('traits', ()))
        labels = genre_catalog.family_labels()
        base_family = next((family for family, label in labels.items()
                            if label.casefold() == base.casefold()), None)
        if base_family is None:
            base_family = _family(base)
        known_families = sum(count for _family, count in description.get('families', ()))
        for family, count in description.get('families', ()):
            if (family == base_family or count < max(3, ceil(.1 * len(keys)))
                    or count < .15 * known_families):
                continue
            style = labels.get(family, family)
            if (style.casefold() not in base.casefold()
                    and not genre_catalog.is_subgenre(base, style)
                    and not genre_catalog.is_subgenre(style, base)):
                candidates.append(f'{base} / {style}')
        known_genres = sum(count for _genre, count in description.get('genres', ()))
        for genre, count in description.get('genres', ()):
            if (count < max(5, ceil(.1 * len(keys))) or count < .15 * known_genres
                    or genre.casefold() in base.casefold()
                    or any(genre_catalog.is_subgenre(genre, component)
                           or genre_catalog.is_subgenre(component, genre)
                           or (_family(genre) and _family(genre) == _family(component))
                           for component in base.split(' / '))):
                continue
            candidates.append(f'{base} / {genre}')
    artists = Counter(metadata.get(key, {}).get('artist') for key in keys)
    artists.pop(None, None)
    artists.pop('', None)
    if not artists and description.get('subtitle'):
        artists[description['subtitle'].split(',')[0].strip()] = 1
    leaders = artists.most_common(2)
    minimum_artist = 1 if len(keys) <= 2 else max(2, ceil(.1 * len(keys)))
    if (leaders and leaders[0][1] >= minimum_artist
            and (len(leaders) == 1 or leaders[0][1] >= 1.3 * leaders[1][1])):
        artist = leaders[0][0]
        candidates.append(f'Music like {artist}' if generic else f'{base} ({artist})')
    pair_minimum = 2 if len(keys) == 2 else max(3, ceil(.12 * len(keys)))
    if (len(leaders) == 2 and leaders[0][1] + leaders[1][1] >= pair_minimum
            and leaders[1][1] >= (1 if len(keys) <= 4 else max(2, ceil(.03 * len(keys))))):
        pair = f'{leaders[0][0]} & {leaders[1][0]}'
        candidates.append(f'Music like {pair}' if generic else f'{base} ({pair})')
    if previous is not None and 2 <= len(keys) <= 10 and len(leaders) == 2:
        # For a small likeness group these are concrete examples of members,
        # even if neither artist is repeated enough to be a dominant cue.
        pair = f'{leaders[0][0]} & {leaders[1][0]}'
        candidates.append(f'Music like {pair}' if generic else f'{base} ({pair})')
    # In a tiny group, all three observed artists can describe the whole
    # cluster even when none is frequent enough to stand for it alone.
    if previous is not None and len(keys) == 3 and len(artists) == 3:
        trio = ' & '.join(artist for artist, _count in artists.most_common(3))
        candidates.append(f'Music like {trio}' if generic else f'{base} ({trio})')
    if previous is not None and len(keys) == 4 and len(artists) >= 3:
        top = artists.most_common(3)
        if sum(count for _artist, count in top) >= 3:
            trio = ' & '.join(artist for artist, _count in top)
            candidates.append(f'Music like {trio}' if generic else f'{base} ({trio})')
    if previous in candidates:
        candidates.remove(previous)
        candidates.insert(0, previous)
    return list(dict.fromkeys(candidates))


def _resolve_collision(group_id, candidates, names, reserved):
    """Find the shortest chain of supported renames that frees a useful label.

    Reserving every old label greedily can strand another group with a song
    title even when its neighbor has a valid artist label available. Only
    change the chain once a free label is found; keep other names untouched.
    """
    owners = {name.casefold(): owner for owner, name in names.items()}
    waiting, paths = deque([group_id]), {group_id: None}
    while waiting:
        group = waiting.popleft()
        for name in candidates[group]:
            key = name.casefold()
            if key in reserved:
                continue
            owner = owners.get(key)
            if owner is None:
                names[group] = name
                while paths[group] is not None:
                    group, name = paths[group]
                    names[group] = name
                return
            if owner not in paths:
                paths[owner] = group, name
                waiting.append(owner)


def refreshed_live(evidence, memberships, definitions, *, metadata=None, reserved=()):
    """Reproject current flat labels after evidence or membership changes.

    Existing identities and representative songs survive when still in their
    group. Only descriptions whose supported facts changed need a SQL write.
    """
    if not definitions:
        return {}
    metadata = metadata or {}
    recordings = [row.sound for row in evidence]
    grouped = defaultdict(list)
    for index, recording in enumerate(recordings):
        if (group_id := memberships.get(recording.key)) is not None:
            grouped[group_id].append(index)
    current = [group for group in definitions if grouped.get(group['id'])]
    nodes = [{'index': index, 'parent': None, 'leaf': True,
              'group_id': group['group_id'], 'rows': grouped[group['id']]}
             for index, group in enumerate(current)]
    named = name_groups({'nodes': nodes}, recordings, previous=current, metadata=metadata)
    reserved = {name.casefold() for name in reserved}
    taken = set(reserved)
    # Reserve current labels first. A newly inferred label must not steal a
    # still-useful name from a later group in this publication.
    taken.update(group['name'].casefold() for group in current)
    refreshed, candidates, unresolved = {}, {}, []
    for node, old in zip(nodes, current, strict=True):
        keys = [recordings[index].key for index in node['rows']]
        description = named[node['index']]
        known = sum(bool(recordings[index].genre) for index in node['rows'])
        prior_name = old['name']
        artists = {metadata.get(key, {}).get('artist') for key in keys}
        prior_is_song = any(prior_name.endswith(f"({metadata.get(key, {}).get('title')})")
                            and metadata[key]['title'] not in artists
                            for key in keys if metadata.get(key, {}).get('title'))
        old_base = old.get('base') or prior_name
        prior_is_numbered = bool(re.search(r' \d+$', prior_name))
        if (not prior_name.casefold().startswith('mixed styles')
                and not prior_is_song and not prior_is_numbered
                and (known < max(3, .8 * len(keys))
                     or genre_catalog.is_subgenre(old_base, description['base']))):
            # A partly erased catalog cannot establish that the earlier
            # specific description became wrong. Keep it until current
            # coverage can support a replacement.
            description['name'] = prior_name
            description['base'] = old.get('base') or description['base']
        taken.discard(old['name'].casefold())
        candidates[old['id']] = _name_candidates(description, keys, metadata=metadata,
                                                 previous=old.get('name'))
        name = next((name for name in candidates[old['id']] if name.casefold() not in taken), None)
        if name is None:
            # Existing groups remain usable while missing catalog facts are
            # enriched; a new split cannot publish without a distinct name.
            name = old['name']
            if prior_is_song or prior_is_numbered or prior_name.casefold().startswith('mixed styles'):
                unresolved.append(old['id'])
        taken.add(name.casefold())
        retained = [key for key in old.get('rep_keys', ()) if key in keys]
        representatives = (retained + [key for key in keys if key not in retained])[:6]
        refreshed[old['id']] = {**description, 'name': name, 'rep_keys': representatives,
                                'display': True}
    names = {group_id: description['name'] for group_id, description in refreshed.items()}
    for group_id in unresolved:
        _resolve_collision(group_id, candidates, names, reserved)
    for group_id, name in names.items():
        refreshed[group_id]['name'] = name
    return refreshed
