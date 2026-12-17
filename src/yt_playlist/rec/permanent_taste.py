"""Prepare a durable baseline from independent, dated listening support."""
from copy import deepcopy
from datetime import date, timedelta

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.core.listening_calendar import day_at
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE, PERMANENT_WORK, SESSION_IDLE_S
from yt_playlist.library.listening_evidence import radio_list_ids
from yt_playlist.library import steering_learning
from yt_playlist.library import listening_evidence
from yt_playlist.library.listening_window import listening_window
from yt_playlist.rec import (listener_affinity, listener_appetite, listener_calibration, listener_familiarity,
                             listener_forecasts, rec_params, recommendation_feedback, transient)
from yt_playlist.rec.dated_support import (DEFAULTS, RULE_NAMES, _advance, _available, _first_day,
                                           add_support, graduate, reading)
from yt_playlist.repos import live_group_queries

POLICY = 'listening-pipeline-v22'
PAGE_SIZE = 512
GROUP_INPUT = 6  # Membership digest in _inputs. None marks an incomplete group replay.


def choice_rules(store):
    """Apply the choice-specific day control with the shared net support test."""
    return {**DEFAULTS, **rec_params.get_params(store, ('permanent_support',)),
            'permanent_days': rec_params.get_param(store, 'choice_saved_days')}


def _evidence_identity(event):
    return tuple(event.get(key) for key in ('account', 'play_id', 'key', 'source', 'at', 'day', 'mix'))


def _eligibility(reader):
    """Use the same exclusions for every page and signature in a pinned read."""
    return reader.memoized_read(('taste-eligibility',), lambda: (
        set(radio_list_ids(reader)), reader.rec_eligibility.generated_only_keys()))


def _collect(reader, work, page_size):
    """Roll the same episodes into independent daily support for live and historical work."""
    rules = work['inputs'][0][3]
    episodes, more = listening_evidence.episode_page(reader, work, page_size, *_eligibility(reader))
    axes_for = {}
    for axis, keys in transient.facets_for(reader, (row['identity_key'] for row, *_ in episodes),
                                          include_groups=True).items():
        for key in keys:
            axes_for.setdefault(key, []).append(axis)
    for row, day, episode in episodes:
        key = row['identity_key']
        artist = next((axis.removeprefix('artist:') for axis in axes_for.get(key, ())
                       if axis.startswith('artist:')), None)
        listener_affinity.observe(work['subjects'], row, day, episode, artist, rules)
        if 'measurement' in row:
            row['measurement'].setdefault('episode', episode)
            row['measurement']['artist'] = artist
            if row['played_at'] < work['since']:
                listener_familiarity.archive_listen(work['familiarity'], row['measurement'], artist)
            if artist and 'artists' in work:
                work['artists'][key] = artist
            account = str(row['account_id'])
            latest = work.setdefault('listening_days', {})
            latest[account] = max(latest.get(account, ''), day)
        if row.get('response_only'):
            continue
        event = dict(key=key, at=row['played_at'], day=day, account=str(row['account_id']))
        if 'status' in row:
            positive = row['status'] == 'LIKE'
            event.update(source='Like' if positive else 'Dislike', direction=1 if positive else -1)
            amount = rules['source_w_like']
        else:
            proof = row.get('completed_at')
            event.update(play_id=row['id'], origin=row['origin'], playback_source=row['playback_source'],
                         known_at=row['known_at'], source='Completed generated play' if proof is not None else 'Play')
            amount = rules['permanent_play']
            if proof is not None:
                amount *= rules['permanent_generated']
                known = day_at(proof, row['timezone'])
                if known > day:
                    event['known_day'] = known
        if 'episodes' in work:
            work['episodes'][_evidence_identity(event)] = episode
        for axis in axes_for.get(key, ()):
            add_support(work['facets'].setdefault(axis, {}), day, episode, amount,
                        event, bounded=False)
    return more


def _inputs(reader, through):
    _, _, next_play = reader.history.taste_play_extent(through)
    # Track exact historical play_events extent/sums through the cutoff so
    # forward listens and unrelated playlist/evidence writes never invalidate an
    # in-progress replay, while historical edits, date moves, and deletions do.
    play_signature, audible = listening_evidence.play_inputs(reader, through)
    rules = rec_params.exit_rules(reader)
    version = [[POLICY, rec_params.get_param(reader, 'recent_horizon_days'), list(rules),
                rec_params.get_params(reader, RULE_NAMES), rec_params.get_param(reader, 'now_window_h'),
                rec_params.get_params(reader, listener_calibration.PARAMETERS),
                rec_params.get_params(reader, listener_forecasts.PARAMETERS)],
               play_signature, reader.history.taste_rating_revision(through),
               listener_affinity.choice_support(reader).get('version'),
               reader.player_events.steering_revision(through),
               reader.player_events.recommendation_feedback_revision(through),
               _group_input(reader),
               listening_evidence.stage_inputs(*_eligibility(reader), rules)]
    return version, next_play, audible


def _group_input(reader):
    # A move changes learned group facets even when listening evidence is
    # unchanged. Hash current scoped placement without retaining a generation.
    return live_group_queries.membership_digest(reader.conn)


def _merge_choices(reader, facets, *, since=-float('inf'), until=float('inf'), episodes=None):
    from yt_playlist.library.listening_window import choice_timezone

    timezone = choice_timezone(reader)
    first_day = day_at(since, timezone) if since != -float('inf') else ''
    last_day = day_at(until, timezone) if until != float('inf') else '9999-12-31'

    def active(day):
        # Choice support has calendar-day precision. Keep that precision rather
        # than inventing a fresh timestamp when historical support is read.
        return first_day <= day <= last_day

    projection = listener_affinity.choice_support(reader)
    mixes = projection.get('mixes', {})
    for descriptor_id, votes in mixes.items():
        descriptor = reader.rec_ledger.mix_descriptor(int(descriptor_id))
        if not descriptor:
            continue
        axes = reader.genres.feature_axes(descriptor['genres'])
        for axis in {f'genre:{axis}' for tokens in axes.values() for axis in tokens if axis}:
            units = facets.setdefault(axis, {})
            for day, (episode, strength, *proof) in votes.items():
                if active(day):
                    event = {'source': 'Mix choice', 'day': day, 'mix': descriptor['label'], 'episode': episode}
                    if proof:
                        event.update(proof[0])
                    if episodes is not None:
                        episodes.setdefault(_evidence_identity(event), episode)
                    add_support(units, day, episode, strength, event, bounded=False)
    confirmed_tracks = projection.get('tracks', {})
    keys = list(confirmed_tracks)
    for offset in range(0, len(keys), PAGE_SIZE):
        check_cancellable_work()
        for axis, matches in transient.facets_for(reader, keys[offset:offset + PAGE_SIZE],
                                                  include_groups=True).items():
            units = facets.setdefault(axis, {})
            for key in matches:
                for day, (episode, strength, *proof) in confirmed_tracks[key].items():
                    if active(day):
                        event = {'key': key, 'source': 'Track choice', 'day': day, 'episode': episode}
                        if proof:
                            event.update(proof[0])
                        if episodes is not None:
                            episodes.setdefault(_evidence_identity(event), episode)
                        add_support(units, day, episode, strength, event, bounded=False)


def _current(reader, document, now):
    if document.get('policy') != POLICY:
        return False
    version, next_play, audible = _inputs(reader, document['through'])
    next_at = document.get('next_at')
    upcoming = (next_play, reader.history.next_taste_rating(document['through']),
                reader.player_events.next_steering_observation(document['through']),
                reader.player_events.next_recommendation_feedback(document['through']))
    return (document.get('inputs') == version and document.get('audible', audible) == audible
            and (next_at is None or now < next_at)
            and all(at is None or now < at for at in upcoming)
            and not reader.player_events.activity_added_before(*document['playback'])
            and not _changed_completions(reader, document, document['through'], now))


def _changed_completions(reader, document, through, now):
    after_id = document.get('completion_after')
    return after_id is not None and (reader.player_events.completion_evidence_added(after_id, through, now)
                                     or reader.history.local_completion_added(through, now))


def _checkpoint(work):
    return tuple(work.get(key) for key in ('inputs', 'until', 'after', 'ratings_after', 'playback', 'completion_after'))


def _same_replay_inputs(previous, current):
    # Preserve multi-page replay progress across ongoing metadata enrichment,
    # group grooming, and changes to choices, steering or feedback.
    # Restart only when policy or historical plays/ratings within the replay
    # cutoff actually changed.
    return bool(previous and len(previous) == len(current) and previous[:3] == current[:3])


def _facet_publication(facets, rules=DEFAULTS, *, latest=None, horizon=None):
    readings = {axis: reading(units, rules, latest=latest, horizon=horizon) for axis, units in facets.items()}
    return {
        'facets': readings,
        'weights': {axis: row['weight'] for axis, row in readings.items() if row['weight'] != 1.},
        'evidence': {axis: [{**event, 'episode': episode, 'vote_day': day, 'amount': amount}
                            for day, (episode, amount, event) in sorted(units.items(), reverse=True)]
                     for axis, units in facets.items()},
    }


def _supplement(reader, facets, until, rules, adjustments, *, subjects, episodes=None):
    _merge_choices(reader, facets, since=adjustments.since, until=until, episodes=episodes)
    listener_affinity.choices(subjects, listener_affinity.choice_support(reader).get('targets', ()),
                              adjustments.since, until, rules)
    for event in steering_learning.repeated_observations(reader, adjustments.steering, until):
        listener_affinity.command(subjects, event, rules['source_w_vibe'])
        if episodes is not None:
            episodes[_evidence_identity(event)] = event['episode']
        add_support(facets.setdefault(event['axis'], {}), event['day'], event['episode'],
                    rules['source_w_vibe'], {key: event[key] for key in ('source', 'at', 'day', 'direction', 'episode')},
                    bounded=False)
    scoped = {}
    for event in recommendation_feedback.repeated_observations(reader, adjustments.feedback, until):
        listener_affinity.command(subjects, event, rules['source_w_feedback'])
        if episodes is not None:
            episodes[_evidence_identity(event)] = event['episode']
        scope = event['scope']
        target = scoped.setdefault(scope, {}) if scope is not None else facets
        add_support(target.setdefault(event['axis'], {}), event['day'], event['episode'],
                    rules['source_w_feedback'], {key: event[key] for key in ('source', 'at', 'day', 'direction', 'episode')},
                    bounded=False)
    return scoped


def _log_changes(store, previous, publication, now):
    weights = publication['weights']
    for axis in sorted(previous.get('weights', {}).keys() | weights.keys()):
        old, new = previous.get('weights', {}).get(axis, 1.), weights.get(axis, 1.)
        if old != new:
            store.rec_signals.log_graduation(axis, 'dated-support',
                publication['facets'].get(axis, {}).get('support', 0.), new / old, new, now)


def _remap_group_votes(reader, previous, rules):
    """Reapply earned recording votes to current groups before adding the live window."""
    retained = {axis: previous['evidence'][axis] for axis in previous['weights']
                if axis.startswith('group:') and axis in previous.get('evidence', {})}
    members = live_group_queries.member_keys(reader.conn, {
        event['key'] for votes in retained.values() for event in votes if event.get('key')})
    grouped = {}
    for axis, votes in retained.items():
        for event in votes:
            target = axis
            if key := event.get('key'):
                if key not in members:
                    continue
                target = 'group:' + members[key]
            episode = event.get('episode') or f"saved:{axis}:{event['vote_day']}"
            add_support(grouped.setdefault(target, {}), event['vote_day'], episode, event['amount'], event)
    remapped = _facet_publication(grouped, rules)
    return {field: {axis: value for axis, value in previous.get(field, {}).items()
                    if not axis.startswith('group:')} | values for field, values in remapped.items()}


def _publish_current(previous, facets, episodes, horizon, through, rules, latest, *,
                     active_ratings=None, active_choices=None):
    """Join live candidates to earned support, never to expired pending votes."""
    result = {key: deepcopy(previous.get(key, {})) for key in ('facets', 'weights', 'evidence')}
    for axis in result['facets'].keys() - result['weights'].keys():
        if axis not in facets:
            del result['facets'][axis]
            result['evidence'].pop(axis, None)
    combined = {}
    affected = set(facets) | result['weights'].keys()
    if active_ratings is not None:
        affected.update(axis for axis, events in result['evidence'].items()
                        if any(event['source'] in ('Like', 'Dislike') for event in events))
    if active_choices is not None:
        affected.update(axis for axis, events in result['evidence'].items()
                        if any(event['source'] in ('Track choice', 'Mix choice') for event in events))
    for axis in affected:
        current_units = {day: unit for day, unit in facets.get(axis, {}).items()
                         if day >= _first_day(through, horizon)}
        units = combined.setdefault(axis, {})
        if axis in previous.get('weights', {}):
            for event in previous.get('evidence', {}).get(axis, []):
                if (active_ratings is not None and event['source'] in ('Like', 'Dislike')
                        and (event.get('account'), event.get('key'), event.get('at')) not in active_ratings):
                    continue
                if (active_choices is not None and event['source'] in ('Track choice', 'Mix choice')
                        and _evidence_identity(event) not in active_choices):
                    continue
                # Older publications omitted the episode, but an overlapping
                # original observation resolves through this live pass. Older
                # nonoverlapping votes have already passed independence checks.
                episode = episodes.get(_evidence_identity(event)) or event.get('episode') or f"saved:{axis}:{event['vote_day']}"
                add_support(units, event['vote_day'], episode, event['amount'], {**event, 'episode': episode})
        if units and reading(units, rules)['weight'] == 1.:
            units.clear()
        combined[axis] = graduate(current_units, horizon, through=through, prior=units, rules=rules)
    publication = _facet_publication(combined, rules, latest=latest, horizon=horizon)
    for axis, row in publication['facets'].items():
        if row['weight'] != 1. or axis not in result['weights'] or previous.get('evidence', {}).get(axis):
            result['facets'][axis] = row
            result['evidence'][axis] = publication['evidence'][axis]
            if row['weight'] != 1.:
                result['weights'][axis] = row['weight']
            else:
                result['weights'].pop(axis, None)
    return result


def _prepare_current(store, now, *, page_size):
    """Publish live, originally dated support before doing any full-history work.

    Never merge a replay's unqualified old votes into these candidates: expired
    support must not become permanent just because catch-up finally reaches it.
    """
    with store.read_view(pinned=True) as reader:
        previous = reader.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
        current = previous.get('current', {})
        current_before = current.get('through', previous.get('through', now))
        horizon = rec_params.get_param(reader, 'recent_horizon_days')
        radio, quarantined = _eligibility(reader)
        if (current.get('horizon') == horizon and current['through'] <= now < current.get('expires_at', 0)
                and _current(reader, current, now)
                and previous.get('affinity', {}).get('revision') == listener_affinity.direct(reader, now)[1]):
            return
        since = now - horizon * 86400
        version, next_play, audible = _inputs(reader, now)
        responses = []
        admitted, eligibility, completion_after = listening_evidence.advance(
            reader, current, since, now, radio, quarantined, measurements=responses)
        window = listening_window(reader, now)
        stages = listening_evidence.handoff(window, admitted)
        plays = listening_evidence.unpack(stages, since)
        rules = version[0][3]
        work = {'until': now, 'after': [since, -1], 'ratings_after': [since, -1],
                'plays': listening_evidence.worker_plays(plays, responses), 'subjects': {},
                'since': since, 'inputs': version, 'captured_ratings': [],
                'facets': {}, 'sessions': {}, 'episodes': {}, 'artists': {}}
        while _collect(reader, work, page_size):
            check_cancellable_work()
        adjustments = listening_evidence.adjustments(reader, since, now, version[4:6])
        scoped = _supplement(reader, work['facets'], now, rules, adjustments,
                             subjects=work['subjects'], episodes=work['episodes'])
        # Until the historical replacement finishes, keep the same usable
        # fallback that was serving before the first dated publication.
        basis = previous or {'weights': {axis: weight for axis, weight in reader.rec_model.baseline_weights(now).items()
                                         if weight != 0.}}
        episodes = work['episodes']
        through = day_at(now, None)
        active_ratings = None
        if (previous.get('policy') == POLICY and previous['inputs'][2] != version[2]):
            active_ratings = set(listening_evidence.active_ratings(reader, work, PAGE_SIZE))
        active_choices = None
        if previous and (previous.get('policy') != POLICY or previous['inputs'][3] != version[3]):
            # An earned vote can predate the active window. Check its original identity
            # against all surviving choices, without redating the remaining votes.
            active_choices = {}
            _merge_choices(reader, {}, until=now, episodes=active_choices)
        latest_day = max((row['day'] for row in plays), default=current.get('latest_day'))
        regrouped = current.get('policy') == POLICY and current['inputs'][GROUP_INPUT] != version[GROUP_INPUT]
        standing = _remap_group_votes(reader, basis, rules) if regrouped else basis
        publication = _publish_current(standing, work['facets'], episodes, horizon, through, rules, latest_day,
                                       active_ratings=active_ratings, active_choices=active_choices)
        # Move expired observations across the boundary before replacing the
        # live window. Corrections to older dates are reconciled by replay.
        prior = previous.get('calibration', {}) if current.get('since', since) <= since else {}
        expired = [r for r in current.get('responses', ()) if r['at'] < since]
        publication['familiarity'] = {}
        if current.get('policy') == POLICY and current['since'] <= since and current['through'] <= now:
            publication['familiarity'] = listener_familiarity.advance_history(
                previous['familiarity'], current, since)
        older_marks = [r for r in current.get('ratings', ()) if r['played_at'] < since]
        trials = []
        publication['calibration'] = listener_calibration.prepare(
            window, since, expired + responses, older_marks + work['captured_ratings'],
            version[0][5], history=prior.get('history'), trials=trials)
        publication['affinity'] = listener_affinity.publish(
            reader, window, publication['calibration'], work, previous.get('affinity', {}))
        playlist_feedback = deepcopy(previous.get('playlist_feedback', {}))
        for scope in scoped.keys() | playlist_feedback.keys():
            facets = scoped.get(scope, {})
            playlist_feedback[scope] = _publish_current(playlist_feedback.get(scope, {}), facets, episodes,
                                                        horizon, through, rules, latest_day)
        actions, next_choice = listener_appetite.prepare(reader, work, adjustments, window)
        next_at = min((at for at in (next_play, next_choice, reader.history.next_taste_rating(now),
                      reader.player_events.next_steering_observation(now),
                      reader.player_events.next_recommendation_feedback(now)) if at is not None), default=None)
        current = {'policy': POLICY, 'inputs': version, 'through': now, 'next_at': next_at,
                   'listener_actions': actions, 'listener_artists': work['artists'],
                   'playback': [reader.player_events.latest_id(), now], 'completion_after': completion_after,
                   'horizon': horizon, 'since': since, 'eligibility': eligibility, 'stages': stages, 'audible': audible,
                   'ratings': work['captured_ratings'], 'latest_day': latest_day, 'responses': responses,
                   'expires_at': window.refresh_at(
                       [row['played_at'] for row in stages['now']] +
                       [r['at'] for r in responses if window.stage(r['at'], r['account']) == 'now'])}
        # Forward plays within the retained horizon have already crossed every
        # stage above. Resume history only for a backlog, late proof or correction.
        forward = (previous.get('policy') == POLICY and not previous.get('partial')
                   and since + SESSION_IDLE_S <= previous['through'] <= now
                   and previous['inputs'][2:] == version[2:]
                   and previous['inputs'][0] == version[0]
                   and 0 <= version[1][0] - previous['inputs'][1][0] < page_size
                   and not reader.rec_proposals.get_proposals(PERMANENT_WORK)
                   and previous['current'].get('eligibility') == eligibility
                   and _inputs(reader, previous['through'])[0] == previous['inputs']
                   and not reader.player_events.activity_added_before(*previous['playback'])
                   # A new ending or pause can affect only starts still in
                   # the live window. Backfilled proof still requires replay.
                   and not _changed_completions(reader, previous, previous['through'], previous['through']))
        # After a long idle gap the worker can still close return windows
        # without revisiting history when no evidence has changed.
        if forward or (not previous.get('partial') and previous.get('inputs') == version
                       and _current(reader, previous, now)):
            forecasts = previous['response_forecasts']
            publication['response_forecasts'] = listener_forecasts.fold_forecasts(
                trials, version[0], deepcopy(forecasts['archive']), forecasts, through=now)
    @finalizer
    def publish_current():
        with atomic_write(store):
            if (store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}) != previous:
                return
            # New evidence belongs to the next pass; a newer destination does not.
            base = previous or {'partial': True, 'through': now}
            if forward:
                base = {key: current[key] for key in
                        ('policy', 'inputs', 'through', 'next_at', 'playback', 'completion_after')}
            elif previous.get('policy') == POLICY and (regrouped or version != previous['inputs']):
                base = {**base, 'qualified': previous.get('qualified', list(previous['weights'])),
                        'checked_at': previous.get('checked_at', current_before)}
                if regrouped:
                    # The live votes now match the new groups, but the complete
                    # history needs regrouping even if a later move is reversed.
                    base['inputs'] = previous['inputs'].copy()
                    base['inputs'][GROUP_INPUT] = None
            store.rec_proposals.put_proposals(PERMANENT_SURFACE, {
                **base,
                **publication, 'playlist_feedback': playlist_feedback, 'current': current}, now)
            _log_changes(store, basis, publication, now)
    publish_current()
    return adjustments


def prepare(store, now, *, page_size=PAGE_SIZE):
    """Current learning owns first use of the worker; history gets one resumable page."""
    adjustments = _prepare_current(store, now, page_size=page_size)
    return _prepare_history(store, now, page_size=page_size, adjustments=adjustments)


def _handoff(work, through, *, final=False):
    """Close completed listening days in order, retaining the open episode across pages."""
    horizon = work['inputs'][0][1]
    earned = work['earned']
    # The last page may end mid-session or before local midnight in another zone.
    boundary = (date.fromisoformat(through) - timedelta(days=2)).isoformat()
    for axis, days in list(work['facets'].items()):
        closed = {day: vote for day, vote in days.items() if final or _available(day, vote) < boundary}
        if not closed:
            continue
        remaining = {day: vote for day, vote in days.items() if day not in closed}
        # A correction can remove support. It cannot give a new facet expired
        # votes that never graduated on that facet before the last checkpoint.
        # A split can reveal two songs that shared one daily vote. Replay
        # those dates through the original qualification windows by group.
        regrouping = work.get('regrouped') and axis.startswith('group:')
        if work.get('floor') and axis not in work['qualified'] and not regrouping:
            closed = {day: unit for day, unit in closed.items() if day >= work['floor']}
        recent, units = _advance(closed, horizon, through if final else boundary, earned.get(axis),
                                 work['inputs'][0][3])
        if units:
            earned[axis] = units
        else:
            earned.pop(axis, None)
        if not final or not units:
            remaining.update(recent)
        if remaining:
            work['facets'][axis] = remaining
        else:
            del work['facets'][axis]


def _prepare_history(store, now, *, page_size, adjustments):
    """Resume one page, then atomically replace the baseline after a consistent replay."""
    with store.read_view(pinned=True) as reader:
        published = reader.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
        if not published.get('partial') and _current(reader, published, now):
            return False
        work = reader.rec_proposals.get_proposals(PERMANENT_WORK) or {}
        expected = _checkpoint(work)
        cutoff = work.get('until', now)
        version, _, _ = _inputs(reader, cutoff)
        if (not _same_replay_inputs(work.get('inputs'), version)
                or reader.player_events.activity_added_before(*work['playback'])
                or _changed_completions(reader, work, cutoff, cutoff)):
            if cutoff != now:
                version, _, _ = _inputs(reader, now)
            current = published['current']
            plays = listening_evidence.unpack(current['stages'], current['since'])
            work = {'inputs': version, 'until': now, 'facets': {}, 'sessions': {}, 'earned': {},
                    'subjects': {}, 'standing': {}, 'familiarity': {}, 'listener_artists': current['listener_artists'],
                    'since': current['since'], 'plays': listening_evidence.worker_plays(plays, current['responses']),
                    'ratings': current['ratings'], 'completion_after': current['completion_after'],
                    'older_responses': [], 'older_ratings': [], 'responses': current['responses'],
                    'after': [-1, -1], 'ratings_after': [-1, -1]}
            if published.get('policy') == POLICY:
                checked = max(published['through'], published.get('checked_at', published['through']))
                work['floor'] = _first_day(day_at(checked, None), version[0][1])
                work['qualified'] = published.get('qualified', list(published['weights']))
                work['regrouped'] = published['inputs'][GROUP_INPUT] != version[GROUP_INPUT]
            # Merge choices and steering into the same day buckets before advancing
            # the replay cursor. Otherwise a late supplement could resurrect a week
            # whose play evidence has already expired.
            requests = listening_evidence.adjustments(reader, -float('inf'), now, version[4:6], tail=adjustments)
            work['scoped'] = _supplement(reader, work['facets'], now, version[0][3], requests,
                                         subjects=work['subjects'])
        elif work['inputs'][GROUP_INPUT] != version[GROUP_INPUT]:
            # A later move can restore the original placement. Remember that
            # this replay saw more than one partition, even if the last page agrees.
            work['inputs'] = work['inputs'].copy()
            work['inputs'][GROUP_INPUT] = None
        player_event_id = reader.player_events.latest_id()
        more = _collect(reader, work, page_size)
        # Only activity at or before the processed evidence can invalidate this page.
        # Later player frames will be visible when a subsequent page reaches their time.
        work['playback'] = [player_event_id, max(work['after'][0], work['ratings_after'][0])]
        forecasts = published.get('response_forecasts', {})
        archive = work.setdefault('forecast_archive', {})
        trials = []
        if more:
            listener_calibration.checkpoint(work, work['playback'][1], trials=trials)
            listener_forecasts.fold_forecasts(trials, version[0], archive, forecasts)
        through = day_at(work['playback'][1] if more else work['until'], None)
        _handoff(work, through, final=not more)
        _handoff({'inputs': work['inputs'], 'facets': work['subjects'], 'earned': work['standing']},
                 through, final=not more)
        if not more:
            rules, horizon = version[0][3], version[0][1]
            latest_day = work.get('latest_day')
            publication = _facet_publication({**work['facets'], **work['earned']}, rules,
                                             latest=latest_day, horizon=horizon)
            current = published['current']
            since = current['since']
            # A live handoff may advance the boundary between replay pages.
            # Keep the latest measurements on the overlapping dates.
            responses = work['older_responses'] + [r for r in work['responses'] if r['at'] < since]
            publication['familiarity'] = listener_familiarity.advance_history(work['familiarity'], work, since)
            ratings = work['older_ratings'] + [r for r in work['ratings'] if r['played_at'] < since]
            window = listening_window(reader, current['through'])
            publication['calibration'] = listener_calibration.prepare(
                window, since, responses + current['responses'],
                ratings + current['ratings'], current['inputs'][0][5], history=work.get('calibration_history'),
                trials=trials)
            publication['response_forecasts'] = listener_forecasts.fold_forecasts(
                trials, version[0], archive, forecasts, through=window.now)
            publication['affinity'] = listener_affinity.publish(
                reader, window, publication['calibration'], work, published['affinity'])
            playlist_feedback = {
                scope: _facet_publication({axis: graduate(days, horizon, through=through, rules=rules)
                                           for axis, days in facets.items()}, rules, latest=latest_day, horizon=horizon)
                for scope, facets in work['scoped'].items()}
            next_like = reader.history.next_taste_rating(work['until'])
            next_steering = reader.player_events.next_steering_observation(work['until'])
            next_feedback = reader.player_events.next_recommendation_feedback(work['until'])
    @finalizer
    def publish_history():
        with atomic_write(store):
            latest_version, next_play, _ = _inputs(store, work['until'])
            if (not _same_replay_inputs(latest_version, version) or store.player_events.activity_added_before(*work['playback'])
                    or _changed_completions(store, work, work['until'], work['until'])):
                return True
            previous = store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
            if previous != published:
                return not _current(store, previous, now)
            latest = store.rec_proposals.get_proposals(PERMANENT_WORK) or {}
            if _checkpoint(latest) != expected:
                return True
            if more:
                store.rec_proposals.put_proposals(PERMANENT_WORK, work, now)
                return True

            # A withdrawal while replay was running must never restore a removed vote.
            if work['inputs'][3] != latest_version[3]:
                store.rec_proposals.put_proposals(PERMANENT_WORK, {}, now)
                return True

            next_at = min((at for at in (next_play, next_like, next_steering, next_feedback) if at is not None),
                          default=None)
            # A historical cutoff cannot undo preferences earned later.
            for scope in previous.get('playlist_feedback', {}):
                playlist_feedback.setdefault(scope, _facet_publication({}))
            for scope, target in [(None, publication), *playlist_feedback.items()]:
                prior = previous if scope is None else previous.get('playlist_feedback', {}).get(scope, {})
                for axis in prior.get('weights', {}):
                    if any(event.get('at', 0) > work['until'] or event['day'] > day_at(work['until'], 'UTC')
                           for event in prior.get('evidence', {}).get(axis, [])):
                        for key in ('facets', 'weights', 'evidence'):
                            target[key][axis] = prior[key][axis]
            # Pages spanning a move describe two different partitions. Keep
            # the current group's votes until a complete pass uses one placement.
            published_inputs = work['inputs']
            if published_inputs[GROUP_INPUT] != latest_version[GROUP_INPUT]:
                for field in ('facets', 'weights', 'evidence'):
                    publication[field] = {axis: row for axis, row in publication[field].items()
                                          if not axis.startswith('group:')}
                    publication[field].update((axis, row) for axis, row in previous[field].items()
                                              if axis.startswith('group:'))
            store.rec_proposals.put_proposals(PERMANENT_SURFACE, {
                'inputs': published_inputs, 'policy': POLICY, 'through': work['until'], 'next_at': next_at,
                **publication, 'playlist_feedback': playlist_feedback, 'playback': work['playback'],
                'completion_after': work['completion_after'], 'current': previous.get('current', {})}, now)
            _log_changes(store, previous, publication, now)
            store.rec_proposals.put_proposals(PERMANENT_WORK, {}, now)
        return (next_at is not None and next_at <= now) or published_inputs != latest_version
    return publish_history()
