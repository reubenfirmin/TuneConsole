"""Compare named parameter sets using one committed recommendation reader."""
from copy import copy
from math import isclose

from yt_playlist.controllers.taste_experiments import PARAMETERS, ProfileSelectionError, TasteExperiments
from yt_playlist.composition.surface_composition import queries
from yt_playlist.rec import rec_params


LIMIT = 24
SHARED_READS = frozenset({
    'active-playback-session', 'listener-window', 'listener-layer-plays',
    'recent-listener-plays', 'recent-recommendation-feedback', 'playlist-centroids',
    'taste-album-inputs', 'audio-tilt-vectors', 'track-preference-facts', 'track-audio-coverage',
    'collaborative-vectors', 'wheelhouse-deep-cuts', 'wheelhouse-rotation',
})
SCORE_FACTORS = (
    ('durable', 'Saved taste match'), ('transient_delta', 'Recent listening'),
    ('session_delta', 'Today'), ('now_delta', 'Current session'), ('audio_delta', 'Sound match'),
    ('combined', 'Total before preferences'), ('rank_base', 'Base after ranking'),
    ('breadth', 'Genre breadth factor'), ('axis_product', 'Preference product'),
    ('axis_cap', 'Preference cap'), ('axis_applied', 'Applied preference factor'),
    ('final', 'Final score'),
)
RECENT_SETTINGS = frozenset({
    'recent_horizon_days', 'play_transient_w', 'like_transient_w', 'skip_transient_w',
    'play_halflife_d', 'like_halflife_d', 'skip_halflife_d', 'mood_halflife_d',
})
CURRENT_WINDOW_SETTINGS = frozenset({'now_window_h', 'now_min_events'})
PREFERENCE_SETTINGS = RECENT_SETTINGS | CURRENT_WINDOW_SETTINGS | {
    'facet_gain', 'facet_mult_min', 'facet_mult_max', 'weight_revert_halflife_d',
    'choice_recent_w', 'choice_halflife_d', 'now_gain', 'session_alpha', 'session_halflife_h',
}


class ExperimentSettings:
    def __init__(self, settings, values):
        self.settings = settings
        self.overrides = {rec_params.SETTING_PREFIX + key: str(value) for key, value in values.items()}

    def get_setting(self, key, default=None):
        if key in self.overrides:
            return self.overrides[key]
        return self.settings.get_setting(key, default)


def compare(store, now, identities):
    with store.read_view(pinned=True) as reader:
        experiments = TasteExperiments(reader.settings, reader.rec_model)
        current = {'id': 'current', 'name': 'Current settings', 'values': experiments.current()}
        available = experiments.profiles()
        selected = [identity for identity in dict.fromkeys(identities) if identity != current['id']]
        if not selected or any(identity not in available for identity in selected):
            raise ProfileSelectionError('Choose one or more saved starting points.')
        matching = next((available[identity] for identity in selected
                         if available[identity]['values'] == current['values']), None)
        baseline = matching or current
        profiles = [baseline, *(available[identity] for identity in selected
                                if available[identity]['values'] != baseline['values'])]
        changes = [[spec for spec in PARAMETERS
                    if profile['values'][spec.name] != current['values'][spec.name]]
                   for profile in profiles[1:]]
        runs = []
        for profile in profiles:
            variant = copy(reader)
            variant.settings = ExperimentSettings(reader.settings, profile['values'])
            # Evidence is pinned, but derived quantities such as choice weights depend on parameters.
            def memo(name, prepare, owner=None, identity=profile['id']):
                key = name if isinstance(name, tuple) and name[0] in SHARED_READS else (identity, name)
                return reader.memoized_read(key, prepare, owner=owner)
            variant._memoized_read = memo
            runs.append(queries(variant).wheelhouse(now, LIMIT, include_traces=True, explain=True))
        tracks = {item.key: item for run in reversed(runs) for item in run['items']}
        order = dict.fromkeys(item.key for run in runs for item in run['items'])
        rows = []
        for key in order:
            results = [_result(run, tracks[key]) for run in runs]
            for result, settings in zip(results[1:], changes, strict=True):
                result.update(_change(results[0], result, settings))
            rows.append({'track': tracks[key], 'results': results, 'factors': _factors(results)})
        return profiles, rows


def _result(run, track):
    key = track.key
    decision = run['decisions'].get(key)
    trace = run['traces'].get(key)
    if decision:
        status = None
    elif key in run['blocked'] or track.artist in run['muted']:
        status = 'Excluded by feedback or preferences'
    elif key in run['candidates']:
        status = f'Outside the top {LIMIT}'
    else:
        status = 'Outside this profile’s candidate shortlist'
    neighbors = {}
    if decision:
        for relation in ('next', 'previous'):
            if (neighbor := decision.get(relation)) and (score := run['traces'].get(neighbor[0])):
                neighbors[relation] = (neighbor[0], neighbor[1], score['final'])
    return {'decision': decision, 'trace': trace, 'status': status, 'neighbors': neighbors}


def _different(values):
    first = values[0]
    return any(value != first and (value is None or first is None
                                   or not isclose(value, first, abs_tol=1e-9))
               for value in values[1:])


def _change(baseline, result, settings):
    old_pick, pick = baseline['decision'], result['decision']
    old_position = old_pick['position'] if old_pick else None
    position = pick['position'] if pick else None
    before, after = baseline['trace'], result['trace']
    score_changed = bool(before and after and _different([before['final'], after['final']]))
    if old_position is None and position is not None:
        kind, outcome = 'entered', 'Entered shortlist'
    elif position is None and old_position is not None:
        kind, outcome = 'left', 'Left shortlist'
    elif position != old_position:
        kind = 'moved'
        outcome = f'Moved {"up" if position < old_position else "down"} {abs(old_position - position)}'
    elif score_changed:
        kind, outcome = 'score', 'Score changed · same rank' if position else 'Score changed'
    else:
        kind = 'same'
        outcome = 'Still outside shortlist' if position is None else 'Same rank'
        if position is not None and before and after:
            outcome = 'Same rank and score'
    explanation = _score_explanation(before, after, score_changed) if before and after else None
    controls = _score_settings(before, after, settings) if explanation else ()
    capped = bool(before and after and _different([before['axis_product'], after['axis_product']])
                  and not _different([before['axis_applied'], after['axis_applied']])
                  and after['axis_product'] > after['axis_cap'])
    return {'kind': kind, 'outcome': outcome, 'explanation': explanation, 'capped': capped,
            'score_changed': score_changed,
            'score_settings': controls,
            'effect': _effect(before, after, controls, capped, score_changed),
            'rank_reason': _rank_reason(baseline, result) if kind == 'score' and pick else None}


def presentation(profiles, rows):
    """Summarize the displayed picks, never imply unchanged scores outside this shortlist."""
    summaries = []
    for index, profile in enumerate(profiles):
        results = [row['results'][index] for row in rows]
        picks = sum(result['decision'] is not None for result in results)
        counts = {kind: sum(result.get('kind') == kind
                            and (kind != 'score' or result['decision'] is not None) for result in results)
                  for kind in ('entered', 'left', 'moved', 'score')}
        held = sum(result.get('kind') == 'same' and result['decision'] is not None for result in results)
        capped = sum(result.get('capped', False) and not result.get('score_changed')
                     and result['decision'] is not None for result in results)
        if index == 0:
            headline, detail = f'{picks} picks', 'Comparison baseline'
        elif counts['entered'] or counts['left']:
            headline = f"{counts['entered']} added, {counts['left']} removed"
            detail = f"{counts['moved']} moved; {counts['score']} changed score only."
        else:
            headline = (f"Same {picks} songs; {counts['moved']} changed position."
                        if counts['moved'] else f'Same {picks} songs, same order.')
            detail = (f"{counts['score']} changed score; {held} kept the same rank and score."
                      if counts['score'] or counts['moved'] else 'Scores unchanged.')
        summaries.append({'profile': profile, 'headline': headline, 'detail': detail,
                          'capped': capped, 'counts': counts})
    changed, held = [], []
    for row in rows:
        (changed if any(result['kind'] != 'same' for result in row['results'][1:]) else held).append(row)
    return {'summaries': summaries, 'changed_rows': changed, 'held_rows': held}


def _effect(before, after, controls, capped, score_changed):
    if not before or not after:
        return None
    names = list(dict.fromkeys(name for _, labels in controls for name in labels))
    setting = ' and '.join(names) if names else 'The settings change'
    if capped:
        return (f'{setting} changed the preference boost, but the {after["axis_cap"]:g}× limit '
                + ('held the score unchanged.' if not score_changed else 'held that boost unchanged.'))
    if score_changed:
        direction = 'raised' if after['final'] > before['final'] else 'lowered'
        return f'{setting} {direction} its score.'
    return None


def _score_settings(before, after, settings):
    """Pair changed controls with their observed components, grouping controls that share an input."""
    factors = []

    def record(label, names):
        labels = [spec.label for spec in settings if spec.name in names]
        if labels:
            factors.append((label, labels))

    if _different([before['axis_product'], after['axis_product']]):
        axes = [trace.get('axes', {}) for trace in (before, after)]
        names = set()
        for axis in ('genre', 'era', 'artist', 'popularity'):
            if _different([values.get(axis) for values in axes]):
                names.update(PREFERENCE_SETTINGS)
                if axis == 'genre' and _different([before.get('breadth'), after.get('breadth')]):
                    names.update(('breadth_bias', 'breadth_gain'))
                if axis == 'popularity':
                    names.add('pop_mainstream_min')
        record('Preference multiplier', names)
    if _different([before['axis_cap'], after['axis_cap']]) and any(
        trace['axis_cap'] < trace['axis_product'] for trace in (before, after)
    ):
        record('Preference cap', {'axis_weight_cap'})
    for field, label, names in (
        ('transient_delta', 'Recent listening', RECENT_SETTINGS | CURRENT_WINDOW_SETTINGS | {'session_alpha'}),
        ('now_delta', 'Current session', CURRENT_WINDOW_SETTINGS | {'now_gain'}),
        ('session_delta', 'Today', CURRENT_WINDOW_SETTINGS | {'session_alpha', 'session_halflife_h'}),
        ('audio_delta', 'Sound match', RECENT_SETTINGS | CURRENT_WINDOW_SETTINGS | {'session_alpha', 'audio_transient_w'}),
    ):
        if _different([before.get(field), after.get(field)]):
            record(label, names)
    return factors


def _rank_reason(baseline, result):
    old_pick, pick = baseline['decision'], result['decision']
    reason = {'same_lane_slot': old_pick['lane'] == pick['lane'] and old_pick['selected'] == pick['selected'],
              'neighbor': None, 'other_lane': pick.get('competing_lane')}
    for relation, order in (('next', 'ahead of'), ('previous', 'behind')):
        if neighbor := result['neighbors'].get(relation):
            key, title, score = neighbor
            old_neighbor = baseline['neighbors'].get(relation)
            held = reason['same_lane_slot'] and bool(old_neighbor and old_neighbor[0] == key)
            if held or not reason['neighbor']:
                reason['neighbor'] = {'order': order, 'title': title, 'score': score, 'held': held}
            if held:
                break
    return reason


def _score_explanation(before, after, score_changed):
    old_raw, raw = before['axis_product'], after['axis_product']
    old_applied, applied = before['axis_applied'], after['axis_applied']
    cap = after['axis_cap']
    if _different([old_raw, raw]) and not _different([old_applied, applied]) and raw > cap:
        effect = 'kept the score the same' if not score_changed else 'kept the applied multiplier the same'
        return f'The preference multiplier went from {old_raw:.4f} to {raw:.4f}. The {cap:.4f} cap {effect}.'
    if _different([old_applied, applied]):
        explanation = f'The applied preference multiplier went from {old_applied:.4f} to {applied:.4f}.'
        if raw > cap:
            explanation += f' The {cap:.4f} cap limited the new multiplier.'
        if _different([before['rank_base'], after['rank_base']]):
            explanation += (f' The base score also went from {before["rank_base"]:.4f}'
                            f' to {after["rank_base"]:.4f}.')
        return explanation
    if _different([before['rank_base'], after['rank_base']]):
        return f'The base score went from {before["rank_base"]:.4f} to {after["rank_base"]:.4f}.'
    return None


def _factors(results):
    traces = [result['trace'] or {} for result in results]
    if not any(traces):
        return []
    readings = [(label, [trace.get(key) for trace in traces]) for key, label in SCORE_FACTORS]
    for axis in dict.fromkeys(axis for trace in traces for axis in trace.get('axes', {})):
        label = next((trace['axis_labels'].get(axis) for trace in traces
                      if trace.get('axis_labels', {}).get(axis)), None)
        readings.append((f'{axis.capitalize()} ({label})' if label else axis.capitalize(),
                         [trace.get('axes', {}).get(axis) for trace in traces]))
    contexts = [{context['name']: context['contribution'] for context in trace.get('contexts', ())}
                for trace in traces]
    readings.extend((name, [context.get(name) for context in contexts])
                    for name in dict.fromkeys(name for context in contexts for name in context))
    factors = [{'label': label, 'values': values, 'changed': _different(values)}
               for label, values in readings]
    return sorted(factors, key=lambda factor: not factor['changed'])
