"""Established interest at the level the listener actually acted on."""
from hashlib import sha256

from yt_playlist.core.listening_calendar import day_at
from yt_playlist.core.rec_model_policy import CHOICE_SUPPORT_SURFACE, PERMANENT_SURFACE
from yt_playlist.rec import dated_support, listener_calibration, listener_confidence, rec_params
from yt_playlist.repos import listener_state


def choice_support(reader):
    return reader.memoized_read(('listener-choice-support',),
                                lambda: reader.rec_proposals.get_proposals(CHOICE_SUPPORT_SURFACE) or {})


def direct(reader, now):
    """Share the current reversible states across the worker's pinned read."""
    def read():
        marks = listener_state.direct_preferences(reader.conn, now)
        return marks, sha256(repr(sorted(marks.items())).encode()).hexdigest()
    return reader.memoized_read(('direct-preferences', now), read)


def for_listener(store, account, now, *, publication=None):
    """Read the prepared estimates without inventing scores for unheard songs."""
    def read():
        document = publication if publication is not None else store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
        model = document.get('affinity', {})
        result = dict(recording={}, artist={}, release={})
        if model and model['through'] <= now:
            rates = document['calibration']['listeners'].get(str(account), {})
            params = rec_params.get_params(store, listener_confidence.PARAMETERS)
            for subject, row in model['subjects'].items():
                owner, level, key = subject.split(':', 2)
                if owner == str(account):
                    result[level][key] = reliable_affinity(row, rates, params)
        return result
    # An injected publication is read outside the memo's dependency capture.
    return read() if publication is not None else store.memoized_read(('listener-affinity', account, now), read)


def reliable_affinity(row, rates, params):
    detail = listener_confidence.assess(row['evidence'], rates, params, row.get('retained', 1.),
                                        direct=row['reason'] == 'direct')
    return dict(row, **detail, raw_score=row['score'], score=row['score'] * detail['reliability']['weight'])


def _vote(subjects, subject, day, episode, amount, event):
    dated_support.add_support(subjects.setdefault(subject, {}), day, episode, amount, event, bounded=False)


def observe(subjects, row, day, episode, artist, rules):
    """One vote per subject and independent day, including measured generated exits."""
    account, key = row['account_id'], row['identity_key']
    event = dict(at=row['played_at'], key=key, direction=1)
    if 'status' in row:
        # The recording's own mark is read as reversible state. Only repeated
        # independently dated actions can establish wider artist interest.
        if artist:
            event.update(source=row['status'], direction=1 if row['status'] == 'LIKE' else -1)
            _vote(subjects, f'{account}:artist:{artist}', day, episode, rules['source_w_like'], event)
        return
    response = row.get('measurement')
    if not response:
        return
    signal = listener_calibration.play_signal(response)
    if signal is None:
        return
    event['source'], event['direction'] = signal
    amount = rules['permanent_play']
    if response['generated'] and event['source'] == 'complete':
        amount *= rules['permanent_generated']
    event.update(origin=response['origin'], known_at=response['known_at'], values=response['values'])
    event['known_day'] = day_at(event['known_at'], response['timezone'])
    _vote(subjects, f'{account}:recording:{key}', day, episode, amount, event)
    if artist:
        _vote(subjects, f'{account}:artist:{artist}', day, episode, amount, event)
    if response['release']:
        _vote(subjects, f"{account}:release:{response['release']}", day, episode, amount, event)


def choices(subjects, targets, since, until, rules):
    for target in targets:
        if not since <= target['at'] <= until or target['known_at'] > until:
            continue
        subject = f"{target['account']}:{target['level']}:{target['key']}"
        event = dict(at=target['at'], source='request', direction=1, action=target['action'],
                     known_at=target['known_at'], known_day=target['known_day'])
        _vote(subjects, subject, target['day'], target['episode'], rules['source_w_feedback'], event)


def command(subjects, event, amount):
    """Only a named artist request can change that artist's standing."""
    if event.get('scope') is not None or event.get('inferred') or not event['axis'].startswith('artist:'):
        return
    subject = f"{event['account_id']}:{event['axis']}"
    proof = {key: event[key] for key in ('source', 'at', 'direction')}
    _vote(subjects, subject, event['day'], event['episode'], amount, proof)


def _valid(subject, event, marks, active):
    if 'action' in event:
        return event['action'] in active
    if event['source'] in ('LIKE', 'DISLIKE'):
        account = subject.split(':', 1)[0]
        mark = marks.get(f"{account}:recording:{event['key']}")
        return mark and mark['status'] == event['source']
    return True


def _estimate(units, rates, window, account, rules, latest, horizon):
    """Apply the common promotion test before adjusting for the listener's usual responses."""
    reading = dated_support.reading(units, rules, latest=latest, horizon=horizon)
    earned = reading['reason'] == 'qualified'
    evidence, balance = [], 0.
    for day, (episode, amount, event) in sorted(units.items()):
        strength = listener_calibration.response_strength(rates, event['source'], amount)
        balance += strength * event['direction']
        layer = 'permanent' if earned else window.stage(event['at'], account)
        evidence.append(dict(event, day=day, episode=episode, amount=amount, strength=strength, layer=layer))
    direction = reading['direction']
    support = max(0., direction * balance)
    score = (direction * rules['permanent_gain'] * reading['retained'] * support /
             (support + rules['permanent_scale'])) if earned else 0.
    return dict(score=score, earned=earned, support=direction * support * reading['retained'] if earned else 0.,
                days=reading['days'], opposing_days=reading['opposing_days'], retained=reading['retained'],
                reason=reading['reason'], evidence=evidence)


def _reconcile(work, previous, marks, active, through, rules, horizon):
    """Replace overlap before advancing. A partial window cannot revoke an earned run."""
    replay = 'standing' in work
    older = work.get('standing', {})
    subjects = work['subjects']
    old = previous.get('subjects', {})
    for subject in subjects.keys() | older.keys() | old.keys() | marks.keys():
        incoming = dict(subjects.get(subject, {}))
        prior = dict(older.get(subject, {}))
        row = old.get(subject, {})
        for event in row.get('evidence', ()):
            day = event['day']
            unit = [event['episode'], event['amount'], event]
            if replay:
                # The live window may have advanced during this historical pass.
                if max(event['at'], event.get('known_at', event['at'])) > work['until']:
                    incoming[day] = unit
            elif row['earned']:
                if event['at'] < work['since']:
                    prior[day] = unit
                elif day in incoming:
                    prior[day] = incoming[day]
        prior = {d: u for d, u in prior.items() if _valid(subject, u[2], marks, active)}
        incoming = {d: u for d, u in incoming.items() if _valid(subject, u[2], marks, active)}
        if prior and dated_support.reading(prior, rules)['reason'] != 'qualified':
            incoming = {**prior, **incoming}
            prior = {}
        units = dated_support.graduate(incoming, horizon, through=through, prior=prior, rules=rules)
        if units or subject in marks:
            yield subject, units


def _apply_mark(row, mark, window, account, rules, horizon):
    status, source, observed = mark['status'], mark['source'], mark['observed_at']
    layer = 'permanent'
    if source in ('api', 'action', 'album_feedback') and observed >= window.now - horizon * 86400:
        layer = window.stage(observed, account)
    row['direct'] = dict(mark, layer=layer)
    if status in ('LIKE', 'DISLIKE'):
        amount = rules['source_w_like' if source in ('api', 'action') else 'source_w_like_synced']
    elif status == 'REJECT':
        amount = rules['source_w_feedback']
    else:
        if status == 'SAVED' and not rules['album_saved_weight']:
            return
        saved = status == 'SAVED' or mark.get('saved')
        amount = rules['album_saved_weight'] if saved else 0.
        amount += max(0., row['support'])
        if status == 'MORE':
            amount = amount * rules['album_feedback_weight'] if amount else rules['source_w_feedback']
    if amount:
        sign = -1 if status in ('DISLIKE', 'REJECT') else 1
        row.update(score=sign * rules['permanent_gain'] * amount / (amount + rules['permanent_scale']),
                   reason='direct')


def publish(reader, window, calibration, work, previous):
    """Reconcile current days against earned support, replacing overlap and withdrawn votes."""
    marks, revision = direct(reader, window.now)
    horizon, rules = work['inputs'][0][1], work['inputs'][0][3]
    latest = dict(work.get('listening_days', {}))
    if 'standing' not in work or previous.get('through', 0) > work['until']:
        for account, day in previous.get('latest', {}).items():
            latest[account] = max(latest.get(account, ''), day)
    active = {target['action'] for target in choice_support(reader).get('targets', ())}
    through = day_at(window.now, None)
    rows = {}
    for subject, units in _reconcile(work, previous, marks, active, through, rules, horizon):
        owner = subject.split(':', 1)[0]
        account = int(owner) if owner.isdigit() else None
        rates = calibration['listeners'].get(owner, {})
        row = rows[subject] = _estimate(units, rates, window, account, rules, latest.get(owner), horizon)
        if subject in marks:
            _apply_mark(row, marks[subject], window, account, rules, horizon)
    return dict(through=window.now, revision=revision, latest=latest, subjects=rows)
