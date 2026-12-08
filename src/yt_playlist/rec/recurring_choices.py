"""Describe the options at offer time and apply one validated NOW correction."""
from dataclasses import dataclass, field
from datetime import datetime
import re

from yt_playlist.core.listening_calendar import zone
from yt_playlist.core.recurring_choice_contract import CONTEXT_POLICY, SCHEMA, SURFACE
from yt_playlist.library.listening_window import choice_timezone
from yt_playlist.rec import musical_character, musical_profiles
from yt_playlist.util import genre_catalog
from yt_playlist.util.years import decade

_VIBES = {'relax': 'relax', 'focus': 'concentrate', 'cruise': 'cruise', 'energize': 'energize',
          'lift my mood': 'uplift', 'let off steam': 'release'}
_WORDS = {'chill': 'intensity:low', 'mellow': 'intensity:low', 'quiet': 'intensity:low',
          'energetic': 'intensity:high', 'driving': 'intensity:high', 'intense': 'intensity:high',
          'instrumental': 'instrumental:high', 'acoustic': 'acoustic:high', 'upbeat': 'happiness:high',
          'melancholy': 'sadness:high'}


def publication(store):
    """The snapshot memo tracks the exact choice owner's setting revision."""
    proposals = getattr(store, 'rec_proposals', None)
    reader = getattr(proposals, 'recurring_choice_publication', None)
    if not callable(reader):
        return None
    value = store.memoized_read(('recurring-now', SCHEMA), reader, owner=SURFACE)
    return value if isinstance(value, dict) else None


def listening_inputs(store, now):
    return [*store.prepared_content.counters(), store.player_events.latest_id(),
            store.player_events.steering_revision(now) or 0]


def listening_changed(store, previous, now, *, inputs=None):
    old = previous.get('listening_inputs')
    inputs = listening_inputs(store, now) if inputs is None else inputs
    return (old is None or len(old) != len(inputs) or old[:2] != inputs[:2]
            or old[3] != inputs[3] or old[2] > inputs[2]
            # An already-recorded exit can become eligible as the replay's
            # time window advances, without the latest event ID changing.
            or store.player_events.completion_evidence_added(old[2], previous['at'], now))


def context(now, timezone, *, history=(), started_at=None, previous_at=None, axes=None, play_count=None,
            trajectory=()):
    clock = datetime.fromtimestamp(now, zone(timezone))
    day_type = 'weekend' if clock.weekday() >= 5 else 'weekday'
    hour, wide = CONTEXT_POLICY['hour'], CONTEXT_POLICY['hour_wide']
    hour = str(clock.hour // hour * hour)
    values = {'hour': hour, 'day_type': day_type, 'hour_day_type': f'{hour}/{day_type}',
              'hour_wide': str(clock.hour // wide * wide)}
    if started_at is not None and started_at <= now:
        count = len(history) if play_count is None else play_count
        values['session_stage'] = 'active' if count >= CONTEXT_POLICY['session_stage'] else 'starting'
        elapsed = now - started_at
        values['session_length'] = str(sum(elapsed >= limit for limit in CONTEXT_POLICY['session_length']))
        values['session_length_detailed'] = str(sum(elapsed >= limit for limit in CONTEXT_POLICY['session_length_detailed']))
    if previous_at is not None and previous_at <= now:
        values['listening_gap'] = str(sum(now - previous_at >= limit for limit in CONTEXT_POLICY['listening_gap']))
    if axes and history:
        trajectory = [axes.get(track.get('genre'), (None, None))[0] for track in history[-2:]]
    for name, genre in zip(('source_genre', 'previous_genre'), reversed(trajectory)):
        if genre:
            values[name] = genre
    return {'timezone': timezone, 'day': clock.date().isoformat(), 'contexts': values, 'session': started_at}


def local_context(store, now, **kwargs):
    return context(now, store.memoized_read(('choice-timezone',), lambda: choice_timezone(store)), **kwargs)


def _word(text, phrase):
    return re.search(r'(?<!\w)' + re.escape(phrase.casefold()) + r'(?!\w)', text) is not None


def _genres(labels, axes):
    result = {}
    for label in labels:
        family, genre = axes.get(label, (None, None))
        if genre:
            result['genre:' + genre] = 1.
        if family and not family.startswith('other:'):
            result['family:' + family] = 1.
    return result


def mix_cues(option, axes):
    """A front-page card teaches only the written promise, even when its tracks are known."""
    shown = ' '.join((option.get('label') or '', option.get('note') or '')).casefold()
    cues = _genres((label for label in option.get('genres', ()) if _word(shown, label)), axes)
    cues.update({key: 1. for word, key in _WORDS.items() if _word(shown, word)})
    cues.update({'vibe:' + key: 1. for label, key in _VIBES.items() if _word(shown, label)})
    for decade in re.findall(r'\b(?:19|20)\d0s\b', shown):
        cues['era:' + decade[:-1]] = 1.
    return _joint(cues)


def track_cues(track, axes):
    """Prepared attributes of the exact song identified in the On Air offer."""
    cues = _genres([track.get('genre')], axes)
    for name in musical_profiles.DIMENSIONS:
        value, support = (musical_character.intensity_evidence(track) if name == 'intensity'
                          else musical_character.dimension(track, name))
        if value is not None and support:
            cues[f'{name}:low' if value < .5 else f'{name}:high'] = abs(value - .5) * 2
    era = decade(track.get('year'))
    if era is not None and 1900 <= era <= 2100:
        cues[f'era:{era}'] = 1.
    for name, fit in ((track.get('musical') or {}).get('vibes') or {}).get('fits', {}).items():
        score = fit.get('score') if isinstance(fit, dict) else None
        if name in _VIBES.values() and type(score) in (float, int) and 0 < score <= 1:
            cues['vibe:' + name] = score
    return _joint(cues)


def _joint(cues):
    intensity = [(key, value) for key, value in cues.items() if key.startswith('intensity:')]
    genre = [(key, value) for key, value in cues.items() if key.startswith('genre:')]
    return cues | {f'{g}/{i}': min(g_weight, i_weight) for g, g_weight in genre for i, i_weight in intensity}


def group_cues(group, axes):
    cues = {}
    genres = group.get('genres', ())
    mass = sum(count for _, count in genres)
    for name, count in genres:
        for key in _genres([name], axes):
            cues[key] = cues.get(key, 0.) + count / mass if mass else 0.
    for name, count in group.get('families', ()):
        if mass and f'family:{name}' not in cues:
            cues[f'family:{name}'] = min(1., count / mass)
    return cues


def direction_value(cues, members):
    return min(cues.get(cue, 0.) for cue in members)


@dataclass(frozen=True)
class Correction:
    publication_id: int
    context: str
    effects: dict
    support: float
    mix_facets: dict
    aliases: dict = field(default_factory=dict)

    def score(self, cues, *, genre_only=None):
        total = sum(abs(weight) for weight in self.effects.values())
        delta = 0.
        for key, weight in self.effects.items():
            members = (key, *self.aliases.get(key, ()))
            is_genre = all('/' not in cue and cue.startswith(('genre:', 'family:')) for cue in members)
            if genre_only is None or genre_only == is_genre:
                delta += weight * direction_value(cues, members)
        return .20 * self.support * delta / max(1., total)

    def capture(self):
        return {'publication_id': self.publication_id, 'context': self.context}


def can_serve(value, now, generation, timezone):
    return (value['generation'] == generation
            and value['audio_version'] == musical_character.VERSION
            and value['taxonomy_version'] == genre_catalog.REVISION and value['timezone'] == timezone
            and value['at'] <= now < value['expires_at'])


def correction(store, now, decision, generation, captured, *, steered=False, live=False):
    if steered or live:
        return None
    fit = publication(store)
    if fit is None:
        return None
    value = fit['document']
    if not can_serve(value, now, generation, captured['timezone']):
        return None
    if decision in value['decisions']:
        # Select one source for this decision. A linked start can support a
        # comparison and qualify as a play without adding two rank adjustments.
        reports = [value['decisions'][decision]]
        if decision == 'mix_card':
            reports.append(value['decisions'].get('home_vibe', {}))
        reports.append(value.get('listening', {}))
        for report in reports:
            contexts = report.get('contexts', {})
            for name, state in captured['contexts'].items():
                key = f'{name}={state}'
                if estimate := contexts.get(key):
                    return Correction(fit['id'], key, estimate['effects'], min(1., estimate['days'] / 14),
                                      value['mix_facets'] if decision == 'mix_card' else {}, estimate['aliases'])
    return None


def snapshot(decision, captured, options, applied=None):
    return {'decision': decision, **captured, 'options': options,
            'projection': applied.capture() if applied else None}
