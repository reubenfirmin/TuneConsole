"""Prepare a durable baseline from independent, dated listening support."""
from copy import deepcopy
from datetime import date, timedelta

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.core.listening_calendar import day_at
from yt_playlist.core.rec_model_policy import CHOICE_SUPPORT_SURFACE, PERMANENT_SURFACE, PERMANENT_WORK
from yt_playlist.library.listening_evidence import GENERATED_COMPLETION_WEIGHT, generated_play, radio_list_ids, verified_completions
from yt_playlist.library import steering_learning
from yt_playlist.library import listening_evidence
from yt_playlist.library.listening_window import listening_window
from yt_playlist.rec import layers, rec_params, recommendation_feedback, transient
from yt_playlist.repos import live_group_queries

POLICY = 'recent-graduation-v12'
PAGE_SIZE = 512
MIN_DAYS = 3
MAX_DAYS = 16
PLAY_SUPPORT = .25
DELIBERATE_SUPPORT = 1.
MIN_SUPPORT = 1.5


def add_support(units, day, episode, amount, evidence=None, *, bounded=True):
    """Keep at most one vote per listening day and per episode for each facet."""
    unit = [episode, amount] if evidence is None else [episode, amount, evidence]
    for known_day, known in units.items():
        if known[0] == episode:
            if _priority(known) < _priority(unit):
                units[known_day] = unit
            return
    if day not in units or _priority(units[day]) < _priority(unit):
        units[day] = unit
    if bounded and len(units) > MAX_DAYS:
        # Preserve the range of dated support and prioritize deliberate evidence.
        oldest, latest = min(units), max(units)
        remove = min((day for day in units if day not in (oldest, latest)),
                     key=lambda day: (units[day][1], day))
        del units[remove]


def _priority(unit):
    event = unit[2] if len(unit) > 2 else {}
    return unit[1], event['at'] if 'direction' in event else 0.


def _direction(unit):
    return unit[2].get('direction', 1) if len(unit) > 2 else 1


def _evidence_identity(event):
    return tuple(event.get(key) for key in ('key', 'source', 'at', 'day', 'mix'))


def reading(units):
    balance = sum(unit[1] * _direction(unit) for unit in units.values())
    support = abs(balance)
    direction = (balance > 0.) - (balance < 0.)
    agreeing = {day: unit for day, unit in units.items() if _direction(unit) == direction}
    days = len(agreeing)
    span = (date.fromisoformat(max(agreeing)) - date.fromisoformat(min(agreeing))).days if days else 0
    deliberate = sum(unit[1] >= DELIBERATE_SUPPORT for unit in agreeing.values())
    ready = days >= MIN_DAYS and deliberate and support >= MIN_SUPPORT
    return {'days': days, 'span_days': span, 'support': support, 'deliberate_days': deliberate,
            'direction': direction, 'opposing_days': len(units) - days,
            'last_day': max(units) if units else None,
            'progress': min(1., days / MIN_DAYS, support / MIN_SUPPORT, deliberate),
            'weight': 1. + direction * .8 * support / (support + 4.) if ready else 1.}


def _first_day(through, horizon):
    return (date.fromisoformat(through) - timedelta(days=horizon - 1)).isoformat()


def _available(day, unit):
    event = unit[2] if len(unit) > 2 else {}
    return max(day, event.get('known_day', day))


def _advance(days, horizon, through, prior):
    """Fold independent listening days forward. Never pool expired pending votes.

    Keep the bounded explanation only after a qualifying window. A later
    opposing vote can neutralize the preference. A fresh run of support is
    then required. A completed replay can be resumed from its earned votes.
    """
    recent, earned = {}, dict(prior or {})
    for known, day, unit in sorted((_available(day, unit), day, unit) for day, unit in days.items()):
        # Collection enforces the instant cutoff. A listener east of the
        # machine can already be on tomorrow's calendar day.
        first = _first_day(known, horizon)
        recent = {d: vote for d, vote in recent.items() if d >= first}
        if day < first:
            continue
        add_support(recent, day, *unit)
        if earned:
            add_support(earned, day, *unit)
            if reading(earned)['weight'] == 1.:
                earned.clear()
        if not earned and reading(recent)['weight'] != 1.:
            earned = dict(recent)
    if through:
        first = _first_day(through, horizon)
        recent = {d: vote for d, vote in recent.items() if d >= first}
    return recent, earned


def graduate(days, horizon, *, through=None, prior=None):
    recent, earned = _advance(days, horizon, through, prior)
    return earned or recent


def _eligibility(reader):
    """Use the same exclusions for every page and signature in a pinned read."""
    return reader.memoized_read(('taste-eligibility',), lambda: (
        set(radio_list_ids(reader)), reader.rec_eligibility.generated_only_keys()))


def _collect(reader, work, page_size):
    from yt_playlist.library.listening_window import advance_playback

    cutoff = work['until']
    if 'plays' in work:
        offset = work.get('offset', 0)
        plays = work['plays'][offset:offset+page_size]
    else:
        plays = reader.history.taste_replay_page(work['after'], cutoff, limit=page_size)
    ratings = reader.history.taste_rating_page(work['ratings_after'], cutoff, limit=page_size, active=True)
    page = [(row, False) for row in plays] + [(row, True) for row in ratings]
    page.sort(key=lambda item: (item[0]['played_at'], item[1], item[0]['id']))
    # Evidence pages can span months. Read backward only along continuous activity.
    sessions = {account: layers.PlaybackSession(account, *state)
                for account, state in work['sessions'].items()}
    radio, quarantined = _eligibility(reader)
    completed = work['completed_plays']
    votes = []
    before = max(work['after'][0], work['ratings_after'][0]) if work.get('sessions_started', True) else -float('inf')
    for row, deliberate in page[:page_size]:
        check_cancellable_work()
        at, account, key = row['played_at'], str(row['account_id']), row['identity_key']
        if at > before:
            advance_playback(reader, sessions, before, at)
        before = at
        if deliberate:
            work['ratings_after'] = [at, row['id']]
            day = day_at(at, row['timezone'])
            session = sessions.get(account)
            episode = session.episode if session and at < session.expires_at else f'like:{account}:{day}'
            source = 'Like' if row['status'] == 'LIKE' else 'Dislike'
            votes.append((key, day, episode, DELIBERATE_SUPPORT, source, at, account, day))
        else:
            work['after'] = [at, row['id']]
            if 'plays' in work:
                work['offset'] = work.get('offset', 0) + 1
            if str(row['id']) in completed:
                session = layers.advance_session(sessions, {'account_id': account, 'at': at})
                votes.append((key, row['day'], session.episode, PLAY_SUPPORT * GENERATED_COMPLETION_WEIGHT,
                              'Completed generated play', at, account, completed[str(row['id'])]))
            elif not generated_play(row, radio):
                session = layers.advance_session(sessions, {'account_id': account, 'at': at})
                if key not in quarantined:
                    votes.append((key, row['day'], session.episode, PLAY_SUPPORT, 'Play', at, account, row['day']))
    work['sessions'] = {account: [state.started_at, state.last_at] for account, state in sessions.items()}
    work['sessions_started'] = True
    axes_for = {}
    for axis, keys in transient.facets_for(reader, (key for key, *_ in votes),
                                          include_groups=True).items():
        for key in keys:
            axes_for.setdefault(key, []).append(axis)
    for key, day, episode, amount, source, at, account, known in votes:
        event = {'key': key, 'source': source, 'at': at, 'day': day, 'account': account}
        if source in ('Like', 'Dislike'):
            event['direction'] = 1 if source == 'Like' else -1
        if known > day:
            event['known_day'] = known
        if 'episodes' in work:
            work['episodes'][_evidence_identity(event)] = episode
        for axis in axes_for.get(key, ()):
            add_support(work['facets'].setdefault(axis, {}), day, episode, amount,
                        event, bounded=False)
    return len(page) >= page_size


def _inputs(reader, through):
    _, _, next_play = reader.history.taste_play_extent(through)
    # Track exact historical play_events extent/sums through the cutoff so
    # forward listens and unrelated playlist/evidence writes never invalidate an
    # in-progress replay, while historical edits, date moves, and deletions do.
    play_signature = list(reader.history.taste_play_signature(through))
    version = [[POLICY, rec_params.get_param(reader, 'recent_horizon_days')],
               play_signature, reader.history.taste_rating_revision(through),
               (reader.rec_proposals.get_proposals(CHOICE_SUPPORT_SURFACE) or {}).get('version'),
               reader.player_events.steering_revision(through),
               reader.player_events.recommendation_feedback_revision(through),
               _group_input(reader),
               listening_evidence.stage_inputs(*_eligibility(reader))]
    return version, next_play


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

    projection = reader.rec_proposals.get_proposals(CHOICE_SUPPORT_SURFACE) or {}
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
    version, next_play = _inputs(reader, document['through'])
    next_at = document.get('next_at')
    upcoming = (next_play, reader.history.next_taste_rating(document['through']),
                reader.player_events.next_steering_observation(document['through']),
                reader.player_events.next_recommendation_feedback(document['through']))
    return (document.get('inputs') == version and (next_at is None or now < next_at)
            and all(at is None or now < at for at in upcoming)
            and not reader.player_events.activity_added_before(*document['playback'])
            and not _changed_completions(reader, document, document['through'], now))


def _changed_completions(reader, document, through, now):
    after_id = document.get('completion_after')
    return after_id is not None and reader.player_events.completion_evidence_added(after_id, through, now)


def _playback_proofs(reader, cutoff, *, since=-1):
    rows = reader.history.listening_window_plays(since, cutoff)
    radio, _ = _eligibility(reader)
    if not any(generated_play(row, radio) for row in rows):
        return {}, None
    calendars = reader.history.listening_calendars()
    completed = verified_completions(reader, rows, cutoff, radio)
    return {str(row['id']): day_at(completed[row['id']], calendars.get(row['account_id']))
            for row in rows if row['id'] in completed}, reader.player_events.latest_id()


def _checkpoint(work):
    return tuple(work.get(key) for key in ('inputs', 'until', 'after', 'ratings_after', 'playback', 'completion_after'))


def _same_replay_inputs(previous, current):
    # Preserve multi-page replay progress across ongoing metadata enrichment,
    # group grooming, and changes to choices, steering or feedback.
    # Restart only when policy or historical plays/ratings within the replay
    # cutoff actually changed.
    return bool(previous and len(previous) == len(current) and previous[:3] == current[:3])


def _facet_publication(facets):
    readings = {axis: reading(units) for axis, units in facets.items()}
    return {
        'facets': readings,
        'weights': {axis: row['weight'] for axis, row in readings.items() if row['weight'] != 1.},
        'evidence': {axis: [{**event, 'episode': episode, 'vote_day': day, 'amount': amount}
                            for day, (episode, amount, event) in sorted(units.items(), reverse=True)]
                     for axis, units in facets.items()},
    }


def _supplement(reader, facets, until, *, since=-float('inf'), episodes=None):
    _merge_choices(reader, facets, since=since, until=until, episodes=episodes)
    for event in steering_learning.repeated(reader, since, until):
        if episodes is not None:
            episodes[_evidence_identity(event)] = event['episode']
        add_support(facets.setdefault(event['axis'], {}), event['day'], event['episode'],
                    DELIBERATE_SUPPORT, {key: event[key] for key in ('source', 'at', 'day', 'direction', 'episode')},
                    bounded=False)
    scoped = {}
    for event in recommendation_feedback.repeated(reader, until, since=since):
        if episodes is not None:
            episodes[_evidence_identity(event)] = event['episode']
        scope = event['scope']
        target = scoped.setdefault(scope, {}) if scope is not None else facets
        add_support(target.setdefault(event['axis'], {}), event['day'], event['episode'],
                    DELIBERATE_SUPPORT, {key: event[key] for key in ('source', 'at', 'day', 'direction', 'episode')},
                    bounded=False)
    return scoped


def _log_changes(store, previous, publication, now):
    weights = publication['weights']
    for axis in sorted(previous.get('weights', {}).keys() | weights.keys()):
        old, new = previous.get('weights', {}).get(axis, 1.), weights.get(axis, 1.)
        if old != new:
            store.rec_signals.log_graduation(axis, 'dated-support',
                publication['facets'].get(axis, {}).get('support', 0.), new / old, new, now)


def _publish_current(previous, facets, episodes, horizon, through, *, active_ratings=None):
    """Join live candidates to earned support, never to expired pending votes."""
    result = {key: deepcopy(previous.get(key, {})) for key in ('facets', 'weights', 'evidence')}
    for axis in result['facets'].keys() - result['weights'].keys():
        if axis not in facets:
            del result['facets'][axis]
            result['evidence'].pop(axis, None)
    combined = {}
    affected = set(facets)
    if active_ratings is not None:
        affected.update(axis for axis, events in result['evidence'].items()
                        if any(event['source'] in ('Like', 'Dislike') for event in events))
    for axis in affected:
        current_units = {day: unit for day, unit in facets.get(axis, {}).items()
                         if day >= _first_day(through, horizon)}
        units = combined.setdefault(axis, {})
        if axis in previous.get('weights', {}):
            for event in previous.get('evidence', {}).get(axis, []):
                if (active_ratings is not None and event['source'] in ('Like', 'Dislike')
                        and (event.get('account'), event.get('key'), event.get('at')) not in active_ratings):
                    continue
                # Older publications omitted the episode, but an overlapping
                # original observation resolves through this live pass. Older
                # nonoverlapping votes have already passed independence checks.
                episode = episodes.get(_evidence_identity(event)) or event.get('episode') or f"saved:{axis}:{event['vote_day']}"
                add_support(units, event['vote_day'], episode, event['amount'], {**event, 'episode': episode})
        if units and reading(units)['weight'] == 1.:
            units.clear()
        combined[axis] = graduate(current_units, horizon, through=through, prior=units)
    publication = _facet_publication(combined)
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
                and _current(reader, current, now)):
            return
        since = now - horizon * 86400
        version, next_play = _inputs(reader, now)
        admitted, eligibility, completion_after = listening_evidence.advance(
            reader, current, since, now, radio, quarantined)
        window = listening_window(reader, now)
        stages = listening_evidence.handoff(window, admitted)
        plays = listening_evidence.unpack(stages, since)
        calendars = reader.history.listening_calendars()
        completed = {str(row['id']): day_at(row['completed_at'], calendars.get(row['account_id']))
                     for row in plays if 'completed_at' in row}
        work = {'until': now, 'after': [since, -1], 'ratings_after': [since, -1],
                'plays': plays,
                'facets': {}, 'sessions': {}, 'sessions_started': False, 'completed_plays': completed, 'episodes': {}}
        while _collect(reader, work, page_size):
            check_cancellable_work()
        scoped = _supplement(reader, work['facets'], now, since=since, episodes=work['episodes'])
        if not work['facets'] and not scoped and not previous:
            return
        # Until the historical replacement finishes, keep the same usable
        # fallback that was serving before the first dated publication.
        basis = previous or {'weights': {axis: weight for axis, weight in reader.rec_model.baseline_weights(now).items()
                                         if weight != 0.}}
        episodes = work['episodes']
        through = day_at(now, None)
        active_ratings = None
        if (previous.get('policy') == POLICY and previous['inputs'][2] != version[2]):
            active_ratings = set()
            after = [-1, -1]
            while page := reader.history.taste_rating_page(after, now, limit=PAGE_SIZE, active=True):
                active_ratings.update((str(row['account_id']), row['identity_key'], row['played_at']) for row in page)
                after = [page[-1]['played_at'], page[-1]['id']]
        publication = _publish_current(basis, work['facets'], episodes, horizon, through,
                                       active_ratings=active_ratings)
        playlist_feedback = deepcopy(previous.get('playlist_feedback', {}))
        for scope in scoped.keys() | playlist_feedback.keys():
            facets = scoped.get(scope, {})
            playlist_feedback[scope] = _publish_current(playlist_feedback.get(scope, {}), facets, episodes,
                                                        horizon, through)
        next_at = min((at for at in (next_play, reader.history.next_taste_rating(now),
                      reader.player_events.next_steering_observation(now),
                      reader.player_events.next_recommendation_feedback(now)) if at is not None), default=None)
        current = {'policy': POLICY, 'inputs': version, 'through': now, 'next_at': next_at,
                   'playback': [reader.player_events.latest_id(), now], 'completion_after': completion_after,
                   'horizon': horizon, 'since': since, 'eligibility': eligibility, 'stages': stages,
                   'expires_at': window.expires_at}
        # Forward plays within the retained horizon have already crossed every
        # stage above. Resume history only for a backlog, late proof or correction.
        forward = (previous.get('policy') == POLICY and since <= previous['through'] <= now
                   and previous['inputs'][2:] == version[2:]
                   and previous['inputs'][0] == version[0]
                   and 0 < version[1][0] - previous['inputs'][1][0] < page_size
                   and not reader.rec_proposals.get_proposals(PERMANENT_WORK)
                   and previous['current'].get('eligibility') == eligibility
                   and _inputs(reader, previous['through'])[0] == previous['inputs']
                   and not reader.player_events.activity_added_before(*previous['playback'])
                   and not _changed_completions(reader, previous, previous['through'], now))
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
            elif previous.get('policy') == POLICY and version != previous['inputs']:
                base = {**base, 'qualified': previous.get('qualified', list(previous['weights'])),
                        'checked_at': previous.get('checked_at', current_before)}
            store.rec_proposals.put_proposals(PERMANENT_SURFACE, {
                **base,
                **publication, 'playlist_feedback': playlist_feedback, 'current': current}, now)
            _log_changes(store, basis, publication, now)
    publish_current()


def prepare(store, now, *, page_size=PAGE_SIZE):
    """Current learning owns first use of the worker; history gets one resumable page."""
    _prepare_current(store, now, page_size=page_size)
    return _prepare_history(store, now, page_size=page_size)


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
        if work.get('floor') and axis not in work['qualified']:
            closed = {day: unit for day, unit in closed.items() if day >= work['floor']}
        recent, units = _advance(closed, horizon, through if final else boundary, earned.get(axis))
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


def _prepare_history(store, now, *, page_size):
    """Resume one page, then atomically replace the baseline after a consistent replay."""
    with store.read_view(pinned=True) as reader:
        published = reader.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
        if not published.get('partial') and _current(reader, published, now):
            return False
        work = reader.rec_proposals.get_proposals(PERMANENT_WORK) or {}
        expected = _checkpoint(work)
        cutoff = work.get('until', now)
        version, _ = _inputs(reader, cutoff)
        if (not _same_replay_inputs(work.get('inputs'), version)
                or reader.player_events.activity_added_before(*work['playback'])
                or _changed_completions(reader, work, cutoff, cutoff)):
            if cutoff != now:
                version, _ = _inputs(reader, now)
            completed_plays, completion_after = _playback_proofs(reader, now)
            work = {'inputs': version, 'until': now, 'facets': {}, 'sessions': {}, 'earned': {},
                    'completed_plays': completed_plays, 'completion_after': completion_after,
                    'after': [-1, -1], 'ratings_after': [-1, -1]}
            if published.get('policy') == POLICY:
                checked = max(published['through'], published.get('checked_at', published['through']))
                work['floor'] = _first_day(day_at(checked, None), version[0][1])
                work['qualified'] = published.get('qualified', list(published['weights']))
            # Merge choices and steering into the same day buckets before advancing
            # the replay cursor. Otherwise a late supplement could resurrect a week
            # whose play evidence has already expired.
            work['scoped'] = _supplement(reader, work['facets'], now)
        player_event_id = reader.player_events.latest_id()
        more = _collect(reader, work, page_size)
        # Only activity at or before the processed evidence can invalidate this page.
        # Later player frames will be visible when a subsequent page reaches their time.
        work['playback'] = [player_event_id, max(work['after'][0], work['ratings_after'][0])]
        through = day_at(work['playback'][1] if more else work['until'], None)
        _handoff(work, through, final=not more)
        if not more:
            publication = _facet_publication({**work['facets'], **work['earned']})
            playlist_feedback = {
                scope: _facet_publication({axis: graduate(days, version[0][1], through=through)
                                           for axis, days in facets.items()})
                for scope, facets in work['scoped'].items()}
            next_like = reader.history.next_taste_rating(work['until'])
            next_steering = reader.player_events.next_steering_observation(work['until'])
            next_feedback = reader.player_events.next_recommendation_feedback(work['until'])
    @finalizer
    def publish_history():
        with atomic_write(store):
            latest_version, next_play = _inputs(store, work['until'])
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
            # Group facets were accumulated across pages. Keep the original
            # placement so a move during replay remains due for the next pass.
            published_inputs = work['inputs']
            store.rec_proposals.put_proposals(PERMANENT_SURFACE, {
                'inputs': published_inputs, 'policy': POLICY, 'through': work['until'], 'next_at': next_at,
                **publication, 'playlist_feedback': playlist_feedback, 'playback': work['playback'],
                'completion_after': work['completion_after'], 'current': previous.get('current', {})}, now)
            _log_changes(store, previous, publication, now)
            store.rec_proposals.put_proposals(PERMANENT_WORK, {}, now)
        return (next_at is not None and next_at <= now) or published_inputs != latest_version
    return publish_history()
