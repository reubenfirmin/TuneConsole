"""Short-lived interest from the current listening window, independent of standing taste."""
from collections import defaultdict
from math import tanh

from yt_playlist.core.listening_calendar import day_at
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE, SESSION_IDLE_S
from yt_playlist.library import listening_window
from yt_playlist.rec import listener_affinity, listener_calibration, listener_confidence, rec_params
from yt_playlist.rec.transient_math import decay_weight


PARAMETERS = ('recent_horizon_days', 'now_gain', 'session_alpha', 'session_halflife_h',
              'play_transient_w', 'skip_transient_w', 'like_transient_w', 'permanent_generated',
              'play_halflife_d', 'skip_halflife_d', 'like_halflife_d', 'mood_halflife_d',
              *listener_confidence.PARAMETERS)


def _commands(reader, adjustments, window):
    """Keep one effective direction per control, scope and session, including a first request."""
    now, active = window.now, window.active
    latest = {}
    for row in (*adjustments.steering, *adjustments.feedback):
        axis = row['axis']
        if not axis or not axis.startswith('artist:'):
            continue
        account, at, started = row['account_id'], row['at'], row['session_started_at']
        if started is None:
            if at + SESSION_IDLE_S <= (active.started_at if active else now):
                continue
            first = listening_window.first_steering_session(reader, at, min(now, at + SESSION_IDLE_S))
            if first is not None:
                if account is not None and account != first.account:
                    continue
                account, started = first.account, first.started_at
            elif at + SESSION_IDLE_S <= now:
                continue
        if started is not None and (not active or (account, started) != (active.account, active.started_at)):
            continue
        scope = row.get('playlist_ytm_id')
        key = account, started, axis, scope, row['source']
        latest[key] = dict(account=account, level='artist', key=axis.removeprefix('artist:'),
                           source=row['source'], direction=row['direction'], at=at, id=row['id'],
                           started=started, playlist=scope)
    return [event for event in latest.values() if event['direction']]


def prepare(reader, work, adjustments, window):
    """Attach only facts missing from the measured starts already in the publication."""
    since, now = work['since'], work['until']
    actions = _commands(reader, adjustments, window)
    marks, _ = listener_affinity.direct(reader, now)
    calendars = reader.history.listening_calendars()
    for subject, mark in marks.items():
        # A sync or a collection membership has no known time of selection.
        at = mark['observed_at']
        if mark['source'] not in ('api', 'action', 'album_feedback') or not since <= at <= now:
            continue
        owner, level, key = subject.split(':', 2)
        account = int(owner) if owner.isdigit() else None
        status = mark['status']
        actions.append(dict(account=account, level=level, key=key, source=status, at=at,
                            day=day_at(at, calendars.get(account)),
                            direction=-1 if status in ('DISLIKE', 'REJECT') else 1))
    # During chronological replay a prepared choice can precede its proof.
    # Wake the current publication at confirmation even without a new write.
    next_choice = None
    for target in listener_affinity.choice_support(reader).get('targets', ()):
        if target['at'] < since:
            continue
        confirmed = max(target['at'], target['known_at'])
        if confirmed <= now:
            actions.append(dict(target, source='request', direction=1))
        elif next_choice is None or confirmed < next_choice:
            next_choice = confirmed
    return actions, next_choice


def _timed(event, window, params, amount, half_life):
    at = event['at']
    timing = window.temporary_evidence(at, event['account'], params['recent_horizon_days'],
                                       session_at=event.get('start_at'))
    if not timing or not amount:
        return None
    age = window.now - at
    freshness = decay_weight(age, half_life)
    strength = amount * freshness
    # Short-term boosts disappear on handoff. The underlying dated evidence
    # keeps fading from its original onset, even across local midnight.
    if timing['layer'] == 'now':
        strength *= 1 + params['now_gain']
    elif timing['layer'] == 'today':
        strength *= 1 + params['session_alpha'] * decay_weight(age, params['session_halflife_h'] / 24)
    return dict(event, **timing, freshness=freshness, contribution=event['direction'] * strength)


def _appetite_response(row, rates, window, params):
    signal = listener_calibration.play_signal(row)
    if not signal:
        return None
    source, direction = signal
    channel = 'skip' if direction < 0 else 'play'
    amount = params[channel + '_transient_w']
    if source == 'complete' and row['generated']:
        amount *= params['permanent_generated']
    strength = listener_calibration.response_strength(rates, source, amount)
    event = {name: row[name] for name in ('account', 'at', 'day', 'known_at', 'origin', 'id', 'key')}
    event.update(source=source, direction=direction, episode=row.get('episode', row['id']), values=row['values'])
    return _timed(event, window, params, strength, params[channel + '_halflife_d'])


def _appetite_action(event, window, params, playlist):
    if 'started' in event:
        if event['playlist'] is not None and event['playlist'] != playlist:
            return None
        if event['started'] is None:
            end = event['at'] + SESSION_IDLE_S
        else:
            session = window.active
            if not session or (session.account, session.started_at) != (event['account'], event['started']):
                return None
            end = session.expires_at
        if window.now < end:
            return dict(event, layer='now', layer_until=end, expires_at=end, contribution=event['direction'])
        return None
    if event['source'] in ('LIKE', 'DISLIKE'):
        return _timed(event, window, params, params['like_transient_w'], params['like_halflife_d'])
    return _timed(event, window, params, 1., params['mood_halflife_d'])


def _estimate(events, rates, params):
    # A live command wins in its scope. Earlier listening cannot outvote
    # today's explicit request or judgment about this particular subject.
    commands = [e for e in events if 'started' in e]
    current = [e for e in events if 'level' in e and e['layer'] in ('now', 'today')]
    if commands:
        kept = [max(commands, key=lambda e: (e['playlist'] is not None, e['at'], e['id']))]
    elif current:
        kept = [max(current, key=lambda e: e['at'])]
    else:
        days = defaultdict(list)
        for event in events:
            days[event['day']].append(event)
        kept = []
        for day in days.values():
            direct = [e for e in day if 'level' in e]
            active = [e for e in day if e['layer'] == 'now']
            # Volume can affect the active session. Carry one vote per
            # independent day once a burst no longer belongs to NOW.
            if direct:
                kept.append(max(direct, key=lambda e: e['at']))
            elif active:
                kept.extend(active)
            else:
                kept.append(max(day, key=lambda e: (e['at'], e['id'])))
    kept.sort(key=lambda e: e['at'])
    detail = listener_confidence.assess(kept, rates, params, kept[-1].get('freshness', 1.),
                                        direct=all('level' in e for e in kept))
    raw = sum(e['contribution'] for e in kept)
    weight = detail['reliability']['weight']
    adjusted = sum(e['contribution'] * (1. if 'level' in e else weight) for e in kept)
    return dict(**detail, score=tanh(adjusted), raw_score=tanh(raw), evidence=kept,
                refresh_at=min(e['layer_until'] for e in kept))


def appetite_votes(current, account, rates, window, params, playlist=None):
    """Apply the same targeting and timing to live and earlier decisions."""
    votes = defaultdict(list)
    for row in current['responses']:
        if row['account'] != account:
            continue
        event = _appetite_response(row, rates, window, params)
        if not event:
            continue
        votes['recording', row['key']].append(event)
        # Skipping one song never issues an artist or album command.
        if event['direction'] > 0:
            if artist := current['listener_artists'].get(row['key']):
                votes['artist', artist].append(event)
            if row['release']:
                votes['release', row['release']].append(event)
    for row in current['listener_actions']:
        if row['account'] == account and (event := _appetite_action(row, window, params, playlist)):
            votes[row['level'], row['key']].append(event)
    return votes


def for_listener(store, account, now, *, playlist=None, publication=None):
    """Age the prepared evidence at decision time without polling for new play or feedback rows."""
    def read():
        document = publication if publication is not None else store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
        current = document.get('current', {})
        result = dict(recording={}, artist={}, release={})
        if 'listener_actions' not in current or current['through'] > now:
            return result
        rates = document['calibration']['listeners'].get(str(account), {})
        window = listening_window.listening_window(store, now)
        params = rec_params.get_params(store, PARAMETERS)
        votes = appetite_votes(current, account, rates, window, params, playlist)
        for (level, key), events in votes.items():
            result[level][key] = _estimate(events, rates, params)
        return result
    return read() if publication is not None else store.memoized_read(('listener-appetite', account, now, playlist), read)
