"""Learn musical preferences from the group or heading the listener chose.

A new choice supports its displayed stable group, not every generated song.
Older saved titles and rough genres can still be interpreted against today's
groups without loading an earlier group tree or version.
"""
from collections import defaultdict, OrderedDict
import hashlib
import json
import os
import re
import threading

from yt_playlist.core.file_paths import document_record_path as record_path
from yt_playlist.rec import choice_bandit, musical_profiles
from yt_playlist.repos.state_document_files import CHOICES

_ESTIMATES_CACHE_LOCK = threading.Lock()
_ESTIMATES_CACHE: OrderedDict[tuple, tuple] = OrderedDict()
_ESTIMATES_CACHE_MAX = 16

POLICY = 'displayed-themes-across-groups-5'


def _words(text):
    return ' '.join(re.findall(r'\w+', (text or '').casefold()))


def _theme_titles(genres):
    names = {}
    for genre in genres:
        names.setdefault(_words(genre), set()).add(genre)
    pattern = re.compile(r'\b(?:' + '|'.join(re.escape(name) for name in sorted(names, key=len, reverse=True))
                         + r')\b') if names else re.compile(r'(?!)')
    return names, pattern


def theme_genres(option, genres, *, titles=None):
    """Prefer the named theme; use rough composition when its title is evocative."""
    names, pattern = titles if titles is not None else _theme_titles(genres)
    title = _words(option.get('label'))
    # "Indie rock" describes the choice more closely than the contained "rock".
    named = {genre for match in pattern.finditer(title) for genre in names[match.group()]}
    return named or {label.strip().casefold() for label in option.get('genres', ())}


def genre_labels(observations, head):
    return {label.strip().casefold() for observation in observations for label in observation['option'].get('genres', ())} | {
        label.strip().casefold() for group in head['groups'] for label, *_ in group.get('genres', ())}


def _daily_scores(responses):
    """Combine each menu independently, keeping only the strongest responses per day."""
    menus = defaultdict(list)
    days = defaultdict(dict)
    for response in responses:
        observation, targets = response
        day = observation['day']
        menus[day, observation['opportunity']].append(response)
        # Preserve the original summation order even when choices from separate
        # menus are interleaved and a group first appears late in a menu.
        for gid in targets:
            days[gid].setdefault(day, (0., 0.))

    for (day, _), choices in menus.items():
        scores = {}
        for observation, targets in choices:
            option = observation['option']
            theme = (option.get('intent'), option.get('label'), option.get('note'), tuple(option.get('genres', ())))
            positive = observation['positive'] / len(targets)
            negative = observation['negative'] / len(targets)
            for gid in targets:
                previous = scores.get(gid)
                if previous is None:
                    scores[gid] = positive, negative, theme
                else:
                    pos, neg, first = previous
                    scores[gid] = max(pos, positive), max(neg, negative), first if first == theme else None
        for gid, (positive, negative, theme) in scores.items():
            # Choosing one of several distinct themes for the same group
            # cancels the negative evidence from its alternatives in this menu.
            if theme is None and positive:
                negative = 0.
            pos, neg = days[gid][day]
            days[gid][day] = max(pos, positive), max(neg, negative)
    return days


def compile(observations, now, head, *, params, excluded, axes=None, estimates_only=False):
    observations = list(observations)
    groups = {group['group_id']: group for group in head['groups']}
    genre_groups = {}
    for group in groups.values():
        for label, *_ in group.get('genres', ()):
            genre_groups.setdefault(label.strip().casefold(), set()).add(group['group_id'])
    family_groups = {}
    for label, members in genre_groups.items():
        family = (axes or {}).get(label, (None, None))[0]
        if family:
            family_groups.setdefault(family, set()).update(members)
    titles = _theme_titles(genre_groups)
    destinations = {}

    def destination(option):
        signature = option.get('label'), tuple(option.get('genres', ())), option.get('group_id')
        if signature in destinations:
            return destinations[signature]
        # Current offers retain the stable identity of the group that actually
        # supplied the card. Old offers have only displayed descriptions.
        if option.get('group_id') in groups:
            matches = (option['group_id'],)
            destinations[signature] = matches
            return matches
        genres = theme_genres(option, genre_groups, titles=titles)
        matches = sorted(set().union(*(genre_groups.get(label, set()) for label in genres)))
        if not matches:
            # An older subgenre may no longer have its own group. Its known
            # genre family still identifies a useful broad musical area.
            matches = sorted(set().union(*(family_groups.get((axes or {}).get(label, (None, None))[0], set())
                                           for label in genres)))
        # A historical theme can span several current groups. Share its
        # support rather than treating each match as a separate choice.
        destinations[signature] = tuple(matches)
        return destinations[signature]

    responses = []
    group_menus = defaultdict(set)
    # Many historical headings map to the same groups. Collect each heading's
    # exposures once, then share the completed sets with its destination groups.
    # Learning responses still retain their per-group, per-menu day limits.
    exposures = {}
    expiry = []
    for observation in observations:
        if estimates_only and observation['positive'] + observation['negative'] == 0:
            continue
        option = observation['option']
        targets = destination(option)
        if not targets:
            excluded['legacy_ambiguous' if option.get('mode_id') is not None else 'unmapped_definition'] += 1
            continue
        if not estimates_only:
            offer = (observation['opportunity'], option['id'])
            shown, chosen = exposures.setdefault(targets, (set(), set()))
            shown.add(offer)
            if observation['selected']:
                chosen.add(offer)
            expiry.append(observation['expires_at'])
        if observation['positive'] + observation['negative'] == 0:
            continue
        responses.append((observation, targets))
        if not estimates_only:
            for gid in targets:
                group_menus[gid].add(observation['opportunity'])
    group_days = _daily_scores(responses)
    visible, picked = {}, {}
    for targets, (shown, chosen) in exposures.items():
        for gid in targets:
            visible.setdefault(gid, set()).update(shown)
            picked.setdefault(gid, set()).update(chosen)
    rows = {}
    for gid, group in groups.items():
        own = group_days[gid].values()
        positive = sum(pos / max(1., pos + neg) for pos, neg in own)
        negative = sum(neg / max(1., pos + neg) for pos, neg in own)
        alpha = 1 + positive
        beta = 1 + negative
        if estimates_only:
            rows[gid] = {'group_id': gid, 'estimate': alpha / (alpha + beta)}
            continue
        rows[gid] = {'group_id': gid,
                     'positive': positive, 'negative': negative,
                     'offered': len(visible.get(gid, ())), 'picked': len(picked.get(gid, ())),
                     'days': len(own), 'menus': sorted(group_menus[gid]),
                     'alpha': alpha, 'beta': beta, 'estimate': alpha / (alpha + beta)}
    if estimates_only:
        # Serving needs these estimates, not another copy of every historical
        # offer and its diagnostic report. The learning calculation is shared.
        return {'rows': list(rows.values())}
    themes = [{key: observation[key] for key in (
        'opportunity', 'positive', 'negative', 'selected', 'day', 'offer_at', 'expires_at')} | {
            'option': {key: value for key, value in observation['option'].items()
                       if key in ('id', 'label', 'note', 'intent', 'genres', 'group_id')}} for observation in observations]
    return {'schema': 1, 'policy': POLICY,
            'parameters': params,
            'at': now, 'expires_at': min(expiry) if expiry else None, 'rows': list(rows.values()),
            'offered': len(set().union(*visible.values())),
            'picked': len(set().union(*picked.values())),
            'excluded': excluded, 'themes': themes, 'state_version': musical_profiles.digest([
                POLICY, params, list(rows.values()), themes])}


def current_state(store, preview, now, *, estimates_only=False):
    """Reuse estimates or remap saved themes, without replaying songs or old trees."""
    parameters = choice_bandit.parameters(store)
    descriptors = tuple(sorted((group['group_id'], tuple(tuple(genre) for genre in group.get('genres', ())))
                               for group in preview['groups']))
    cache_key = None
    db_path = getattr(store, '_db_path', None)
    if estimates_only and db_path is not None and CHOICES.available(store.conn):
        ref = CHOICES.reference(store.conn, 'group_choice_bandit')
        if ref is not None:
            try:
                st = os.stat(record_path(CHOICES.directory(store.conn), ref[0]))
                descriptors_digest = hashlib.sha256(repr(descriptors).encode()).hexdigest()
                params_key = json.dumps(parameters, sort_keys=True, separators=(',', ':'))
                cache_key = (
                    str(db_path), tuple(ref), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
                    descriptors_digest, params_key,
                )
            except OSError:
                cache_key = None
            if cache_key is not None:
                with _ESTIMATES_CACHE_LOCK:
                    entry = _ESTIMATES_CACHE.get(cache_key)
                    if entry is not None:
                        _ESTIMATES_CACHE.move_to_end(cache_key)
                        cached_at, min_expires_at, rows_tuple = entry
                        if cached_at <= now and (min_expires_at is None or now < min_expires_at):
                            return {'rows': [dict(row) for row in rows_tuple]}
                        return {}

    stats = store.rec_proposals.get_proposals('group_choice_bandit') or {}
    if stats.get('at', now) > now or stats.get('parameters') != parameters:
        return {}
    themes = [theme for theme in stats.get('themes', ()) if theme['expires_at'] > now]
    if not themes:
        return {}
    # Current descriptors can reinterpret saved choices after a group move.
    result = store.memoized_read(('group-choice-current', stats.get('state_version'), descriptors,
                                len(themes), estimates_only),
        lambda: compile(themes, now, preview, params=parameters,
            excluded=dict.fromkeys(stats.get('excluded', {}), 0),
            axes=store.genres.feature_axes(genre_labels(themes, preview)), estimates_only=estimates_only))
    if cache_key is not None:
        min_expires_at = min(theme['expires_at'] for theme in themes)
        rows_tuple = tuple(dict(row) for row in result.get('rows', ()))
        with _ESTIMATES_CACHE_LOCK:
            _ESTIMATES_CACHE[cache_key] = (stats.get('at', now), min_expires_at, rows_tuple)
            _ESTIMATES_CACHE.move_to_end(cache_key)
            while len(_ESTIMATES_CACHE) > _ESTIMATES_CACHE_MAX:
                _ESTIMATES_CACHE.popitem(last=False)
    return result


def current_allocation(store, preview, now, *, prior=None, recent=None):
    """The effective serving input, excluding report timestamps and diagnostics."""
    from yt_playlist.rec import score_weights

    return allocation(preview, current_state(store, preview, now, estimates_only=True),
                      score_weights.group_preferences(store, preview, now, prior=prior, recent=recent))


def mix_allocation(store, preview, now, *, recent=None):
    from yt_playlist.library import mix_listening

    if recent is None:
        recent = mix_listening.recent_group_leans(store, now)
    return current_allocation(store, preview, now,
                              prior=mix_listening.group_prior(store, preview, now), recent=recent)


def recurring_mix_allocation(store, preview, allocation, correction):
    """Reweight each group once by how well its musical facets match the current context."""
    import math
    from yt_playlist.rec import recurring_choices

    groups = [group for group in preview['groups']
              if group.get('display', True) and allocation.get(group['group_id'], 0.) > 0.]
    if len(groups) < 2:
        return allocation
    axes = store.memoized_read(('recurring-group-genres',
                                tuple((group['group_id'], tuple(tuple(label) for label in group.get('genres', ())))
                                      for group in groups)),
        lambda: store.genres.feature_axes({label for group in groups for label, _ in group.get('genres', ())}))
    scores = {group['group_id']: correction.score(recurring_choices.group_cues(group, axes)
              | correction.mix_facets.get(group['group_id'], {})) for group in groups}
    if len(set(scores.values())) == 1:
        return allocation
    weights = {identity: weight * math.exp(scores.get(identity, 0.)) for identity, weight in allocation.items()}
    total = sum(weights.values())
    return {identity: weight / total for identity, weight in weights.items()} if total else allocation


def allocation(head, stats=None, preferences=None):
    """Conserve musical-area mass while refining within each area; no independent sibling tickets."""
    groups = {group['group_id']: group for group in head['groups']}
    estimates = {row['group_id']: row['estimate'] for row in (stats or {}).get('rows', [])}
    preferences = preferences or {}
    # Every current group contributes once. Size is Library scoped and
    # preferences adjust the mass without imposing a hierarchy.
    raw = {gid: group['size'] * estimates.get(gid, .5) * preferences.get(gid, 1.)
           for gid, group in groups.items()}
    total = sum(raw.values())
    return {gid: weight / total for gid, weight in raw.items()} if total else {}
