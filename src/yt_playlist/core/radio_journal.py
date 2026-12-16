"""Compact On Air facts. A queue slot is never evidence that audio played."""


def menu_event(menu_id, options, at):
    return dict(kind='menu', at=at, menu=menu_id, options=[
        dict(slot=option['position'] - 1, active=option.get('active', False),
             group=option.get('group_id') or option.get('mode_id'),
             recordings=[track.get('recording_id') for track in option['tracks']])
        for option in options if option['tracks']])


def offered(events, capture, at):
    if capture and not any(event.get('menu') == capture['menu_id'] and event['kind'] == 'menu'
                           for event in reversed(events)):
        events.append(menu_event(capture['menu_id'], capture['options'], at))


def slot(events, track, occurrence, at, *, group=None):
    events.append(dict(kind='slot', at=at, occurrence=occurrence,
                       recording=track.get('recording_id'), group=group,
                       duration=track.get('duration')))


def has_visit(events, occurrence):
    """Return True if occurrence already has a slot/play visit since the last replay."""
    for event in reversed(events):
        if event['kind'] == 'replay':
            return False
        if event['kind'] in ('slot', 'play') and event.get('occurrence') == occurrence:
            return True
    return False


def finish(events, occurrence, at, reason, *, audible=None, started=None, capture=None,
           track=None, group=None):
    """Continuation retries refer to the same visit. A replay has a new slot."""
    visit = next((event for event in reversed(events) if event['kind'] in ('slot', 'play')), None)
    if (not visit or visit.get('occurrence') != occurrence):
        if not (track is not None and audible and started is not None and started <= at):
            return False
        if capture and any(e.get('occurrence') == occurrence and e.get('capture') == capture for e in reversed(events)):
            return False
        slot(events, track, occurrence, started, group=group)
        visit = events[-1]
    if 'ended_at' in visit or visit.get('exit') not in (None, 'unknown'):
        return False
    visit.update(exit=reason, ended_at=at)
    if audible and started is not None and started <= at:
        visit.update(started_at=started, audible_s=audible)
        visit.pop('timing', None)
        if visit['kind'] == 'play':
            visit['at'] = started
        if capture:
            visit['capture'] = capture
    return True


def historical(state):
    """Recover saved order without attributing old catalog play dates to this episode."""
    events = []
    for track in state.get('heard', ()):
        slot(events, track, None, None)
    for key, choice in state.get('choices', {}).items():
        if not isinstance(choice, dict):
            continue
        menu = choice.get('menu_id')
        option = choice.get('option_id') or choice.get('id')
        if not menu or not option:
            continue
        track = next((t for t in state.get('tracks', ()) if t.get('key') == key), {})
        events.append(dict(kind='seed' if 'option_id' in choice else 'choice', at=None, menu=menu,
                           option=option, recording=track.get('recording_id')))
    return events


def recover_choices(events, episode, evidence):
    """Only for offline reads. Old checkpoints sometimes kept just the seed choice."""
    for response in evidence.records('response'):
        details = response.get('details') or {}
        if response['kind'] != 'choice' or details.get('episode_id') != episode:
            continue
        menu, option = response['opportunity_id'], response['option_id']
        saved = next((e for e in events if e.get('menu') == menu and e.get('option') == option), None)
        if saved:
            saved['at'] = response['at']
        elif 'slot' in details and not any(e.get('menu') == menu and e.get('slot') == details['slot']
                                           for e in events):
            saved = dict(kind='choice', at=response['at'], menu=menu, slot=details['slot'])
            events.append(saved)
        if not saved or 'slot' not in details:
            continue
        saved.update(slot=details['slot'], kind='song' if details.get('recording_key') else 'choice')
        offer = evidence.get('opportunity', menu)
        if offer and offer.get('episode_id') == episode:
            offered(events, dict(menu_id=menu, options=offer['options']), offer['at'])
            for branch in offer['options']:
                if branch['id'] == option:
                    target = details.get('recording_key')
                    track = next((t for t in branch['tracks'] if not target or t['key'] == target), {})
                    saved['recording'] = track.get('recording_id')


def timeline(events, plays, feedback):
    """Combine scoped observations with app decisions, keeping missing measurements unknown."""
    result = list(events)
    ratings = {(e['recording'], e['at'], e['status']) for e in events if e['kind'] == 'rating'}
    captures, saved, slots = {}, {}, {}
    for i, event in enumerate(events):
        if event.get('capture'):
            captures[event['recording'], event['capture']] = i
        elif event['kind'] == 'play':
            saved[event['recording'], event['at']] = i
        elif event['kind'] == 'slot':
            slots.setdefault(event['recording'], []).append(i)
    facts = iter(feedback)
    fact = next(facts, None)
    for index, play in enumerate(plays):
        recording, start = play['recording_id'], play['played_at']
        capture = play['local_capture_id']
        i = captures.get((recording, capture)) if capture else saved.get((recording, start))
        # The native song report can arrive before the associated queue rotation.
        candidates = slots.get(recording)
        while i is None and candidates:
            candidate = candidates.pop(0)
            visit = events[candidate]
            if visit.get('ended_at', start) >= start and visit.get('exit') != 'failed':
                i = candidate
        visit = events[i] if i is not None else {}
        event = dict(visit, kind='play', at=visit.get('started_at', start), recording=recording,
                     audible_s=play['audible_s'] if play['audible_s'] is not None else visit.get('audible_s'),
                     exit=visit.get('exit', 'unknown'))
        if capture:
            event['capture'] = capture
            if 'started_at' in visit:
                event['audible_s'] = visit['audible_s']
            else:
                # The local ledger timestamps its listen threshold or completion.
                event['timing'] = 'capture'
        if play['local_completed_at'] and event['exit'] == 'unknown':
            event.update(exit='completed', ended_at=play['local_completed_at'])
        until = plays[index + 1]['played_at'] if index + 1 < len(plays) else float('inf')
        while fact and fact['at'] < until:
            if (play['video_id'] and fact['video_id'] == play['video_id']
                    and fact['account_id'] == play['account_id'] and start <= fact['at']):
                if fact['kind'] == 'confirmed_rating':
                    key = (recording, fact['at'], fact['status'])
                    if key not in ratings:
                        result.append(dict(kind='rating', at=fact['at'], recording=recording, status=fact['status']))
                        ratings.add(key)
                elif fact['kind'] == 'next' and event['exit'] in ('unknown', 'skip'):
                    event.update(exit='rating_advance' if fact['rating_advance'] else 'skip', ended_at=fact['at'])
                elif event['exit'] == 'unknown' and fact['kind'] == 'ended':
                    event.update(exit='completed', ended_at=fact['at'])
                elif fact['kind'] in ('track_exit', 'bye'):
                    event.setdefault('ended_at', fact['at'])
            fact = next(facts, None)
        if i is None:
            result.append(event)
        else:
            result[i] = event
    for i, event in enumerate(result):
        if event['kind'] == 'slot' and 'started_at' in event:
            result[i] = dict(event, kind='play', at=event['started_at'])
    return sorted(result, key=lambda event: event['at'] if event['at'] is not None else float('inf'))
