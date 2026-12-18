"""Compile and replay detached listening observations without application acquisition."""
import hashlib
from datetime import date

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core import mix_choice_policy as mix_choices
from yt_playlist.core.choice_capture_contract import FORMATS
from yt_playlist.core.choice_learning_state import INTEREST_CONTEXTS_PER_LAYER
from yt_playlist.rec import choice_attribution, choice_patterns, choice_summary, home_format_rules, permanent_taste
from yt_playlist.rec.choice_learning import has_standing_support, interest_key

INTEREST_POLICY = 'listener-layer-contexts-v14'
INTENT_REPORT = 3


def compile_facts(all_offers, all_responses, now, *, halflife, attribution, album_ids,
                  timezone=None, calendars=None, playback_episodes=None, listener_support=None,
                  mix_descriptor=None, heart_recordings=None, horizon=30, search_recordings=None,
                  rules=permanent_taste.DEFAULTS):
    offers = {row['id']: row for row in all_offers if row['observed_at'] <= now and row['at'] <= now}
    responses = sorted((r for r in all_responses if r['observed_at'] <= now and r['at'] <= now),
                       key=lambda r: (r['at'], r['kind'] != 'visible', r['id']))
    eligible = choice_attribution.observed_responses(responses, now)
    rows = {format: dict(offered=0, visible=0, opens=0, choices=0, predicted_choices=0,
        top_choice_hits=0, reciprocal_rank=0., starts=0, saves=0, returns=0, promotions=0,
        experience=0, independent_episodes=0) for format in FORMATS}
    seen, episodes, stages = {}, {f: set() for f in FORMATS}, set()
    for offer in offers.values():
        rows[offer['format']]['offered'] += 1
    for event in eligible:
        check_cancellable_work()
        offer = offers.get(event['opportunity_id'])
        if not offer or event['at'] < offer['at']:
            continue
        row, oid = rows[offer['format']], offer['id']
        if event['kind'] == 'visible':
            if oid not in seen:
                row['visible'] += 1
            seen.setdefault(oid, set()).update(event['visible'])
        elif event['kind'] == 'choice':
            row['choices'] += 1
            episodes[offer['format']].add(offer['episode_id'])
            prediction = [identity for identity in offer.get('prediction') or [] if identity in seen.get(oid, set())]
            if event['option_id'] in prediction:
                row['predicted_choices'] += 1
                rank = prediction.index(event['option_id']) + 1
                row['top_choice_hits'] += int(rank == 1)
                row['reciprocal_rank'] += 1 / rank
        elif event['kind'] in {'open', 'start', 'save', 'promote', 'return', 'experience'}:
            key = oid, event['kind'], event['option_id']
            if key not in stages:
                field = {'open': 'opens', 'start': 'starts', 'save': 'saves',
                         'promote': 'promotions', 'return': 'returns', 'experience': 'experience'}
                row[field[event['kind']]] += 1
                stages.add(key)
    actions = choice_attribution.actions(offers, eligible, attribution)
    provenance = [choice_attribution.provenance(action) for action in actions]
    calendars = calendars or {}
    choice_days = {action['choice']['id']: choice_attribution.calendar_day(
        action['choice']['at'], facts, timezone, calendars) for action, facts in zip(actions, provenance)}
    outcomes = choice_summary.summarize(actions, FORMATS, choice_days)
    for format, row in rows.items():
        row.update(outcomes[format])
        row['returns'] += row['return_days']
        row['independent_episodes'] = len(episodes[format])
        row['top_choice_rate'] = row['top_choice_hits'] / row['predicted_choices'] if row['predicted_choices'] else None
        row['mean_reciprocal_rank'] = row['reciprocal_rank'] / row['predicted_choices'] if row['predicted_choices'] else None
    watermark = hashlib.sha256(canonical([sorted(offers), [r['id'] for r in responses]])).hexdigest()
    report = dict(schema=1, at=now, watermark=watermark, formats=rows, status='observational',
        promotion_supported=False, source_opportunities=len(offers), source_responses=len(responses),
        home_format=home_format_rules.compile_usage(offers, eligible, now, halflife),
        patterns=choice_patterns.summarize(actions, eligible, offers, mix_descriptor=mix_descriptor))
    report['intent'] = listening_intent(actions, eligible, offers, now,
        timezone=timezone, calendars=calendars, heart_recordings=heart_recordings or {})
    learned, moments = [], set()
    for action, facts in zip(actions, provenance):
        format = action['offer']['format']
        if format == 'radio':
            continue
        if format == 'search':
            choice = action['choice']
            selected = action['option'].get('recording_id')
            if (choice['kind'] != 'choice' or type(selected) is not int or
                    str(selected) != choice['option_id'] or
                    (choice.get('details') or {}).get('recording_id') != selected or
                    selected not in (search_recordings or {})):
                continue
            song = search_recordings[selected]
            action = {**action, 'song': song, 'outcomes': [
                row for row in action['outcomes']
                if (row.get('details') or {}).get('recording_id') in (selected, song[0])
                and not row['details'].get('continuation')]}
            facts = choice_attribution.provenance(action)
        moment = facts.get('choice_account_id'), facts.get('choice_start_at')
        if None not in moment:
            moments.add(moment)
        learned.append((action, facts, moment))
    playback = playback_episodes(moments) if playback_episodes else {}
    dated = [(action, facts, playback.get(moment, action['offer']['episode_id']))
             for action, facts, moment in learned]
    compiled = _interests(dated, album_ids, timezone, calendars, horizon, rules)
    if listener_support is not None:
        listener_support.update(_facet_support(dated, timezone, calendars, album_ids))
    standing, temporary = [], []
    for row in sorted(compiled, key=lambda row: -row['at']):
        (standing if has_standing_support(row, rules['permanent_days']) else temporary).append(row)
    standing.sort(key=lambda row: -min(row['days'], row['episodes']))
    contexts = sorted(standing[:INTEREST_CONTEXTS_PER_LAYER] + temporary[:INTEREST_CONTEXTS_PER_LAYER],
                      key=lambda row: -row['at'])
    projection = dict(schema=3, policy=INTEREST_POLICY, at=now, watermark=watermark,
                      contexts_total=len(compiled), contexts=contexts)
    dates = {}
    album_days = choice_summary.attributed_album_track_days(actions, choice_days, album_ids=album_ids,
        support=dates, playback={decision['choice']['id']: episode for decision, _, episode in dated})
    projection['album_track_days'] = {r['option_id']: album_days[r['option_id']]
        for r in contexts if r['format'] == 'albums' and r['option_id'] in album_days}
    projection['album_dates'] = {key: dates[key] for key in projection['album_track_days']}
    projection['interest_version'] = hashlib.sha256(canonical([
        INTEREST_POLICY, contexts, projection['album_dates']])).hexdigest()
    return report, projection, offers, eligible


def listening_intent(actions, responses, offers, now, *, timezone, calendars, heart_recordings):
    from yt_playlist.library.listen_derive import response_class

    rows = {format: dict(days=0, sessions=0, songs_played=0, finished=0, skipped=0, liked=0)
            for format in ('albums', 'mixes', 'radio', 'search')}
    dates = []
    days = {format: set() for format in rows}
    songs = {format: set() for format in rows}
    identified_onsets = {format: set() for format in rows}
    unidentified_starts = {format: [] for format in rows}
    finished = {format: set() for format in rows}
    skipped = {format: set() for format in rows}
    liked = {format: set() for format in rows}
    for action in actions:
        event = action['choice']
        # A heart is an outcome, never an additional choice of music.
        if event['kind'] == 'save' and event['id'].startswith('rating:'):
            continue
        format = action['offer']['format']
        provenance = choice_attribution.provenance(action)
        days[format].add(choice_attribution.calendar_day(event['at'], provenance, timezone, calendars))
        if format != 'radio' or action['option'].get('intent') != 'direction':
            rows[format]['sessions'] += 1
        episode = action['offer']['episode_id']
        for outcome in action['outcomes']:
            details = outcome.get('details') or {}
            kind = outcome['kind']
            if kind == 'start' or (kind == 'experience' and not details.get('kind')):
                recording = details.get('recording_id')
                video = details.get('video_id')
                if recording is not None or video:
                    identity = ('recording', recording) if recording is not None else ('video', video)
                    songs[format].add((episode, identity, outcome['at']))
                    identified_onsets[format].add((episode, outcome['at']))
                elif kind == 'start' and not details.get('continuation'):
                    unidentified_starts[format].append((episode, ('option', outcome['option_id']), outcome['at']))
            elif kind == 'experience' and details.get('kind') in {'track_exit', 'ended', 'bye'}:
                classification = response_class(details)
                receipt = details.get('response_id', outcome['id'])
                if classification == 'completion':
                    finished[format].add(receipt)
                elif classification == 'skip' and details['kind'] == 'track_exit':
                    skipped[format].add(receipt)
    for format in rows:
        for episode, identity, at in unidentified_starts[format]:
            if (episode, at) not in identified_onsets[format]:
                songs[format].add((episode, identity, at))
    for event in responses:
        offer = offers.get(event['opportunity_id'])
        if not offer or event['at'] < offer['at']:
            continue
        details = event.get('details') or {}
        dates.append(choice_attribution.calendar_day(event['at'],
            {'choice_account_id': details.get('account_id')}, timezone, calendars))
        if event['kind'] == 'save' and event['id'].startswith('rating:'):
            video = details.get('video_id')
            recording = heart_recordings.get(event['id'], details.get('recording_id'))
            identity = ('recording', recording) if recording is not None else ('video', video)
            if recording is not None or video:
                liked[offer['format']].add(identity)
    for format, row in rows.items():
        row['days'] = len(days[format])
        row['songs_played'] = len(songs[format])
        row['finished'] = len(finished[format])
        row['skipped'] = len(skipped[format])
        row['liked'] = len(liked[format])
    end = choice_attribution.calendar_day(now, {}, timezone, calendars) if dates else None
    return dict(version=INTENT_REPORT, rows=rows, start=min(dates) if dates else None, end=end,
        dates=(date.fromisoformat(min(dates)).strftime('%b %d, %Y') + ' – ' +
               date.fromisoformat(end).strftime('%b %d, %Y')) if dates else None)


def _proof(decision, provenance, day, timezone, calendars, *, onset=False, video=None):
    """Late corroboration cannot move the original choice into a newer window."""
    event = decision['choice']
    known = max(event['observed_at'], decision['offer']['observed_at'])
    outcomes = [row['observed_at'] for row in decision['outcomes']
                if row['kind'] in ('start', 'save', 'promote', 'return') and
                ((not onset and video is None) or (row['kind'] == 'start'
                 and not row['details'].get('continuation')
                 and (video is None or row['details'].get('video_id') == video)))]
    if outcomes:
        known = max(known, min(outcomes))
    available = choice_attribution.calendar_day(known, provenance, timezone, calendars)
    return {'known_day': available} if available > day else None


def _interests(decisions, album_ids, timezone, calendars, horizon, rules):
    groups, episode_groups = {}, {}
    for decision, provenance, episode in decisions:
        offer, option, event = (decision[key] for key in ('offer', 'option', 'choice'))
        format = offer['format']
        details = event.get('details') or {}
        tracks = details.get('tracks', option.get('tracks')) or []
        keys = (details['keys'] if 'keys' in details else
                option.get('keys') if 'tracks' not in details and option.get('keys') else
                [track['key'] for track in tracks if track.get('key')])
        option_id = album_ids[event['option_id']] if format == 'albums' else event['option_id']
        if format == 'search':
            recording, key = decision['song']
            option_id, keys = str(recording), [key]
        interest = dict(format=format, option_id=option_id, mode_id=option.get('mode_id'),
            intent=option.get('intent'), keys=sorted(set(keys))[:100], feature=option.get('feature'),
            basis=option.get('basis'), at=event['at'], episode=offer['episode_id'], opportunity_id=offer['id'],
            **provenance)
        if format == 'mixes':
            interest.update(keys=[], feature=None, mode_id=None, basis=mix_choices.PRECISION,
                descriptor_id=option.get('descriptor_id') if option.get('genres_complete') else None)
        identity = interest_key(interest)
        group = groups.setdefault(identity, {'episodes': {}, 'units': {}})
        amount = choice_attribution.strength(decision)
        prior, strength = group['episodes'].get(episode, (interest, 0.))
        if episode != interest['episode']:
            prior = interest
        if 'choice_start_at' not in prior and 'choice_start_at' in interest:
            prior = {**prior, 'choice_start_at': interest['choice_start_at']}
            if 'choice_account_id' not in prior and 'choice_account_id' in interest:
                prior['choice_account_id'] = interest['choice_account_id']
        group['episodes'][episode] = prior, max(strength, amount)
        day = choice_attribution.calendar_day(prior['at'], prior, timezone, calendars)
        permanent_taste.add_support(group['units'], day, episode, amount,
                                    _proof(decision, provenance, day, timezone, calendars), bounded=False)
        episode_groups.setdefault(episode, set()).add(identity)
    rows = []
    for group in groups.values():
        episodes = group['episodes']
        latest_episode = max(episodes, key=lambda key: episodes[key][0]['at'])
        latest, strength = episodes[latest_episode]
        support = permanent_taste.reading(permanent_taste.graduate(group['units'], horizon, rules=rules), rules)
        rows.append({**latest, 'days': len(group['units']), 'episodes': len(episodes),
            'sustained': support['deliberate_days'] > 0 and support['weight'] > 1.,
            'episode_support': strength / len(episode_groups[latest_episode])})
    return rows


def _facet_support(decisions, timezone, calendars, album_ids):
    mixes, tracks, targets = {}, {}, []
    for decision, provenance, episode in decisions:
        offer, option, event = (decision[key] for key in ('offer', 'option', 'choice'))
        day = choice_attribution.calendar_day(event['at'], provenance, timezone, calendars)
        strength = choice_attribution.strength(decision)
        if (descriptor := option.get('descriptor_id')) and offer['format'] == 'mixes' and option.get('genres_complete'):
            permanent_taste.add_support(mixes.setdefault(str(descriptor), {}), day, episode, strength,
                _proof(decision, provenance, day, timezone, calendars), bounded=False)
            continue
        # A track needs a deliberate target and its own verified onset.
        if 'song' in decision and any(row['kind'] == 'start' for row in decision['outcomes']):
            key = decision['song'][1]
            permanent_taste.add_support(tracks.setdefault(key, {}), day, episode, strength,
                _proof(decision, provenance, day, timezone, calendars, onset=True,
                       video=option.get('video_id')), bounded=False)
            level = 'recording'
        elif offer['format'] == 'albums':
            level, key = 'release', album_ids[event['option_id']]
        else:
            continue
        # Keep the owner and the original decision before grouping by date.
        # A save has its own reversible membership state. A queue continuation
        # cannot manufacture another request for the release or its tracks.
        start = next((row for row in decision['outcomes'] if row['kind'] == 'start'
                      and not (row.get('details') or {}).get('continuation')), None)
        if start is not None and event['kind'] == 'choice':
            known = max(event['observed_at'], offer['observed_at'], start['at'], start['observed_at'])
            targets.append(dict(level=level, key=key, account=provenance.get('choice_account_id'),
                                day=day, episode=episode, at=event['at'], start_at=start['at'], action=event['id'],
                                known_at=known, known_day=choice_attribution.calendar_day(
                                    known, provenance, timezone, calendars)))
    version = hashlib.sha256(canonical([INTEREST_POLICY, mixes, tracks, targets])).hexdigest()
    return {'version': version, 'mixes': mixes, 'tracks': tracks, 'targets': targets}


def replay_facts(offers, events, captured, now, predictor=None):
    withdrawn = {e['details'].get('action_id') for e in events if e['kind'] == 'withdraw'}
    forecasts, visible, choices, episodes = {}, {}, set(), {}
    counts = {f: dict(choices=0, scored=0, hits=0, unseen=0, unscored=0, future_context=0,
        missing_context=0, released_context=0, unsupported_precision=0) for f in FORMATS}
    timeline = [(offer['observed_at'], 0, oid, offer) for oid, offer in offers.items()]
    timeline.extend((e['observed_at'], 1, e['id'], e) for e in events)
    for _at, phase, _identity, event in sorted(timeline):
        check_cancellable_work()
        if phase == 0:
            offer, oid = event, event['id']
            context, options, reason = captured[oid]
            forecasts[oid] = ((predictor.predict(context, options) if predictor else offer['prediction'])
                             if reason is None else None)
            if reason is not None:
                counts[offer['format']][reason] += 1
            continue
        if event['id'] in withdrawn or event['kind'] == 'withdraw':
            continue
        offer = offers.get(event['opportunity_id'])
        if not offer or event['at'] < offer['at']:
            continue
        oid = offer['id']
        if event['kind'] == 'visible':
            visible.setdefault(oid, set()).update(event['visible'])
        elif event['kind'] == 'choice':
            choices.add(event['id'])
            row = counts[offer['format']]
            row['choices'] += 1
            prediction = forecasts[oid]
            if event['option_id'] not in visible.get(oid, set()):
                row['unseen'] += 1
            elif not prediction or event['option_id'] not in prediction:
                row['unscored'] += 1
            else:
                order = [identity for identity in prediction if identity in visible[oid]]
                hit = int(order[0] == event['option_id'])
                row['scored'] += 1
                row['hits'] += hit
                unit = offer['format'], offer['episode_id'], int(event['at'] // 86400)
                episodes.setdefault(unit, []).append(hit)
        if predictor and (offer['format'] != 'mixes' or getattr(predictor, 'mix_precision', None) == mix_choices.PRECISION):
            predictor.observe(event)
    for format, row in counts.items():
        units = [sum(values) / len(values) for unit, values in episodes.items() if unit[0] == format]
        row['episode_days'] = len(units)
        row['episode_day_mean'] = sum(units) / len(units) if units else None
        if len(units) >= 2:
            import numpy as np
            rng = np.random.default_rng(141)
            means = np.concatenate([rng.choice(units, (min(32, 2000 - start), len(units)),
                replace=True).mean(axis=1) for start in range(0, 2000, 32)])
            row['interval95'] = list(map(float, np.quantile(means, [.025, .975])))
        else:
            row['interval95'] = None
    return dict(schema=1, at=now, formats=counts, basis='recorded menus only', status='diagnostic',
                promotion_supported=False, source_ids=sorted(choices))
