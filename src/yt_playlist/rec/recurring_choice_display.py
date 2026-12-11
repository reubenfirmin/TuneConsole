"""User-facing labels and evidence for the publication used by recommendations."""
from yt_playlist.core.recurring_choice_contract import CONTEXT_POLICY, DECISIONS
from yt_playlist.library.listening_window import choice_timezone
from yt_playlist.rec import group_viz, recurring_choices, vibe_presets
from yt_playlist.util import genre_catalog


CHOICE_LABELS = {'mix_card': 'Mix Tape cards', 'radio_seed': 'On Air starting songs',
                 'radio_switch': 'On Air stream switches', 'home_vibe': 'Home Vibe choices'}
SOUND_LABELS = {
    'intensity': ('Lower energy', 'Higher energy'), 'tempo': ('Slower tempo', 'Faster tempo'),
    'groove': ('Less groove', 'More groove'), 'instrumental': ('More vocals', 'More instrumental'),
    'acoustic': ('Less acoustic', 'More acoustic'), 'relaxed': ('Less relaxed', 'More relaxed'),
    'happiness': ('Less upbeat', 'More upbeat'), 'sadness': ('Less melancholy', 'More melancholy'),
    'aggression': ('Less aggressive', 'More aggressive'), 'density': ('Sparser sound', 'Denser sound'),
}
DAY_LABELS = {'weekday': 'Weekdays', 'weekend': 'Weekends'}
CONTEXT_GROUPS = (
    ('Time and day', ('hour', 'hour_wide', 'hour_day_type', 'day_type')),
    ('Within a session', ('session_stage', 'session_length', 'session_length_detailed')),
    ('Since the last play', ('listening_gap',)),
    ('Music just heard', ('source_genre', 'previous_genre')),
)


def view(store, now):
    fit = recurring_choices.publication(store)
    if fit is None:
        return {'state': 'waiting', 'sources': [], 'live_checks': []}
    document = fit['document']
    reports = [(CHOICE_LABELS[key], document['decisions'][key])
               for key in DECISIONS if key != 'home_vibe' and key in document['decisions']]
    if 'listening' in document:
        reports.insert(0, ('Songs played', document['listening']))
    families = (genre_catalog.family_labels() if any(report['contexts'] or report.get('candidates')
                                                   for _, report in reports) else {})
    sources = [_source(title, report, families) for title, report in reports]
    if document['vibe_selections']['choices']:
        sources.insert(1, _vibe_source(document, families))
    # This page shows theories, not an inventory of every evidence source.
    sources = [source for source in sources if source['patterns'] or source['candidates']]
    if not any(source['patterns'] for source in sources):
        state = 'sparse'
    elif recurring_choices.can_serve(document, now, (group_viz.prepared(store) or {}).get('generation'),
                                     choice_timezone(store)):
        state = 'available'
    else:
        state = 'waiting'
    live_checks = [{'title': CHOICE_LABELS[key], **document['live_checks'][key]}
                   for key in DECISIONS if key != 'home_vibe' and document['live_checks'][key]['choices']]
    return {'state': state, 'sources': sources, 'live_checks': live_checks}


def _vibe_source(document, families):
    evidence = document['vibe_selections']
    fitted = document['decisions']['home_vibe']
    source = _source('Home Vibe choices', {**fitted, 'candidates': {}}, families)
    candidates = []
    for item in evidence['developing']:
        if item['situation'] in fitted['contexts']:
            continue
        situation = _situation(item['situation'], families)
        label = vibe_presets.PRESETS[item['preset']]['label']
        group = next((title for title, names in CONTEXT_GROUPS
                      if item['situation'].partition('=')[0] in names), 'Other situations')
        candidates.append({'situation': situation, 'group': group, 'status': 'Developing',
            'lead': f'{label} selected here on separate days', 'display_lead': label,
            'evidence': _count(item['choices'], 'deliberate selection', 'deliberate selections'),
            'support_primary': _count(item['choices'], 'selection', 'selections'),
            'support_secondary': '', 'support_days': item['days'], 'days': item['days'],
            'direct_days': item['days'], 'support_day_label': 'Days with this Vibe choice',
            'show_total_days': False, 'contrast': None, 'validation_days': None,
            'more': [], 'less': []})
    source['candidates'] = candidates
    all_items = source['patterns'] + candidates
    source['preview'] = sorted(all_items, key=lambda item: (item['status'] != 'Established',
                                      -item['support_days'], item['situation']))[:3]
    source['groups'] = [{'title': label, 'items': [item for item in all_items if item['group'] == label]}
                        for label, _ in CONTEXT_GROUPS]
    source['groups'] = [group for group in source['groups'] if group['items']]
    source['evidence'] = (_count(evidence['choices'], 'deliberate Vibe selection',
                                 'deliberate Vibe selections') + ' across '
                          + _count(evidence['days'], 'day', 'days'))
    source['kind'] = 'home_vibe'
    return source


def _source(title, report, families):
    patterns = [_pattern(key, estimate, families) for key, estimate in report['contexts'].items()]
    candidates = [_candidate(key, estimate, families)
                  for key, estimate in report.get('candidates', {}).items()]
    for item in patterns:
        item['status'] = 'Established'
    for item in candidates:
        item['status'] = 'Developing'
    all_items = patterns + candidates
    strongest = max((item['support_days'] for item in all_items), default=0)
    for item in all_items:
        item['evidence_width'] = round(100 * item['support_days'] / strongest) if strongest else 0
    ranked = sorted(all_items, key=lambda item: (
        item['status'] != 'Established', -item['direct_days'], -item['days'], -item['contrast'], item['situation']))
    preview, seen_groups = [], set()
    for status in ('Established', 'Developing'):
        matching = [item for item in ranked if item['status'] == status]
        for item in matching:
            if len(preview) < 3 and item['group'] not in seen_groups:
                preview.append(item)
                seen_groups.add(item['group'])
        for item in matching:
            if len(preview) < 3 and item not in preview:
                preview.append(item)
    groups = [{'title': label, 'items': [item for item in ranked if item['group'] == label]}
              for label, _ in CONTEXT_GROUPS]
    groups = [group for group in groups if group['items']]
    return {'title': title, 'evidence': _evidence(report),
            'patterns': patterns,
            'candidates': candidates, 'preview': preview, 'groups': groups}


def _count(value, singular, plural):
    return f'{value:,} {singular if value == 1 else plural}'


def _evidence(report):
    days = _count(report['days'], 'day', 'days')
    sessions = (f" in {_count(report['episodes'], 'session', 'sessions')}" if 'episodes' in report else '')
    if 'choices' in report:
        started = (f"; {_count(report['started'], 'choice followed by a play', 'choices followed by a play')}"
                   if 'started' in report else '')
        return _count(report['choices'], 'choice', 'choices') + f' across {days}{sessions}{started}'
    direct = _count(report['direct'], 'song you played yourself', 'songs you played yourself')
    generated = _count(report['generated'], 'automatically picked song you finished',
                       'automatically picked songs you finished')
    return f'{direct} and {generated} across {days}{sessions}'


def _pattern(key, estimate, families):
    more, less = [], []
    for cue, effect in sorted(estimate['effects'].items(), key=lambda item: -abs(item[1])):
        if effect:
            labels = dict.fromkeys(_cue_label(part, families) for part in (cue, *estimate['aliases'].get(cue, ())))
            (more if effect > 0 else less).append(' with '.join(labels))
    try:
        situation = _situation(key, families)
    except (ValueError, KeyError, IndexError):
        situation = 'Listening situation'
    group = next((label for label, names in CONTEXT_GROUPS if key.partition('=')[0] in names),
                 'Other situations')
    lead = (f'More likely: {more[0]}' if more else f'Less likely: {less[0]}' if less else 'No clear direction')
    if 'choices' in estimate:
        support_primary = _count(estimate['choices'], 'choice', 'choices')
        support_secondary = (_count(estimate['started'], 'choice followed by a play', 'choices followed by a play')
                             if 'started' in estimate else '')
    else:
        support_primary = _count(estimate['direct'], 'song you played yourself', 'songs you played yourself')
        support_secondary = _count(estimate['generated'], 'automatically picked song you finished',
                                   'automatically picked songs you finished')
    support_days = estimate['direct_days'] if 'direct' in estimate else estimate['days']
    support_day_label = 'Days with songs you chose' if 'direct' in estimate else 'Days with choices'
    return {'situation': situation, 'group': group, 'evidence': _evidence(estimate),
            'days': estimate['days'], 'direct_days': estimate.get('direct_days', estimate['days']),
            'contrast': max((abs(value) for value in estimate['effects'].values()), default=0),
            'support_days': support_days, 'support_day_label': support_day_label,
            'show_total_days': 'direct' in estimate,
            'validation_days': estimate.get('validation_days'),
            'lead': lead, 'support_primary': support_primary, 'support_secondary': support_secondary,
            'more': more, 'less': less}


def _candidate(key, estimate, families):
    result = _pattern(key, estimate, families)
    result['lead'] = result['lead'].replace('More likely:', 'May favor:').replace('Less likely:',
                                                                             'May favor less:')
    return result


def _cue_label(cue, families):
    genre, separator, intensity = cue.partition('/intensity:')
    if separator:
        return f'{_cue_label(genre, families)} with {_cue_label("intensity:" + intensity, families).lower()}'
    name, _, value = cue.partition(':')
    if name == 'vibe' and value in vibe_presets.PRESETS:
        return vibe_presets.PRESETS[value]['label']
    if name == 'era':
        return f'{value}s'
    if name in SOUND_LABELS and value in ('low', 'high'):
        return SOUND_LABELS[name][value == 'high']
    title = genre_catalog.family_label(value.replace('_', ' ').title())
    return families.get(value, title) if name == 'family' else title


def _situation(key, families):
    name, _, value = key.partition('=')
    if name == 'day_type':
        return DAY_LABELS[value]
    if name.startswith('hour'):
        hour, _, day = value.partition('/')
        start = int(hour)
        width = CONTEXT_POLICY['hour_wide' if name == 'hour_wide' else 'hour']
        hours = f'{_clock(start)} to {_clock(start + width)}'
        return f'{DAY_LABELS[day]}, {hours}' if day else hours
    if name in ('source_genre', 'previous_genre'):
        track = 'Last track' if name == 'source_genre' else 'Two tracks back'
        return f'{track} was {_cue_label("genre:" + value, families)}'
    if name == 'session_stage':
        return 'First few tracks' if value == 'starting' else 'After a few tracks'
    bounds = CONTEXT_POLICY[name]
    index = int(value)
    if index == 0:
        duration = f'Less than {_duration(bounds[0])}'
    elif index == len(bounds):
        duration = f'At least {_duration(bounds[-1])}'
    else:
        duration = f'{_duration(bounds[index - 1])} to {_duration(bounds[index])}'
    return f'{duration} since the last play' if name == 'listening_gap' else f'{duration} into listening'


def _duration(seconds):
    return f'{seconds // 3600} hours' if seconds >= 3600 else f'{seconds // 60} minutes'


def _clock(hour):
    if hour % 24 == 0:
        return 'midnight'
    if hour == 12:
        return 'noon'
    return f'{hour % 12} {"AM" if hour < 12 else "PM"}'
