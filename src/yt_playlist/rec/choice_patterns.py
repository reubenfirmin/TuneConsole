"""Descriptive counts from frozen Mix Tape menus and observed On Air actions."""
from collections import Counter


LANES = {'wheelhouse': 'Wheelhouse', 'explore': 'From your catalog',
         'fresh': 'Fresh', 'comfort': 'Comfort', 'temporal': 'Decades'}
VERSION = 'recorded-choice-patterns-v2'


def _genre(option):
    tracks = option.get('tracks') or []
    value = tracks[0].get('genre') if tracks else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def summarize(actions, responses, offers, *, mix_descriptor=None):
    """Count decisions, and count radio track onsets separately from decisions."""
    lanes, genres, transitions = Counter(), Counter(), Counter()
    sources, destinations, radio_genres, recent = Counter(), Counter(), {}, []
    changes = radio_choices = 0
    descriptors = {}
    for action in actions:
        offer, option = action['offer'], action['option']
        if offer['format'] == 'mixes':
            descriptor_id = option.get('descriptor_id')
            if descriptor_id is not None and mix_descriptor is not None:
                if descriptor_id not in descriptors:
                    descriptors[descriptor_id] = mix_descriptor(descriptor_id)
                option = {**descriptors[descriptor_id], **option}
            lane = option.get('intent')
            if lane in LANES:
                lanes[lane] += 1
            for name in set(option.get('genres') or []):
                if isinstance(name, str) and name.strip():
                    genres[name.strip().casefold()] += 1
        elif offer['format'] == 'radio':
            radio_choices += 1
            if option.get('intent') != 'direction':
                continue
            source = next((row for row in offer['options'] if row.get('active')), None)
            if source is None or str(source['id']) == str(option['id']):
                continue
            changes += 1
            start, destination = _genre(source), _genre(option)
            # A recurring departure or destination need not repeat the whole pair.
            # Each known side counts even when the other side lacks a genre tag.
            if start:
                start = radio_genres.setdefault(start.casefold(), start)
                sources[start] += 1
            if destination:
                destination = radio_genres.setdefault(destination.casefold(), destination)
                destinations[destination] += 1
            if start and destination and start.casefold() != destination.casefold():
                transitions[(start, destination)] += 1
                recent.append((action['choice']['at'], action['choice']['id'], start, destination))

    played = set()
    for response in responses:
        offer = offers.get(response['opportunity_id'])
        if not offer or offer['format'] != 'radio':
            continue
        details = response.get('details') or {}
        video = details.get('video_id')
        if video and (response['kind'] == 'start' or
                      response['kind'] == 'experience' and details.get('continuation')):
            played.add((offer['episode_id'], response['at'], video))

    mix_total = sum(lanes.values())
    return {
        'mixes': {
            'total': mix_total,
            'lanes': [{'name': label, 'count': lanes[lane],
                       'percent': round(100 * lanes[lane] / mix_total) if mix_total else 0}
                      for lane, label in LANES.items() if lane != 'temporal' or lanes[lane]],
            'genres': [{'name': name, 'count': count} for name, count in genres.most_common(6)],
        },
        'radio': {
            'changes': changes, 'tracks': len(played),
            'percent': round(100 * changes / radio_choices) if radio_choices else None,
            'transitions': [{'source': source, 'destination': destination, 'count': count}
                            for (source, destination), count in transitions.most_common(6)],
            'sources': [{'name': name, 'count': count} for name, count in sources.most_common(6)],
            'destinations': [{'name': name, 'count': count} for name, count in destinations.most_common(6)],
            'recent': [{'source': source, 'destination': destination}
                       for _, _, source, destination in sorted(recent, reverse=True)[:6]],
        },
    }
