"""Select exact listening evidence using playback provenance and verified progress."""
from bisect import bisect_right
from dataclasses import dataclass, field
from hashlib import sha256
from math import nextafter

from yt_playlist.core.history_policy import EXACT_TOLERANCE_S
from yt_playlist.core.listening_calendar import day_at
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE, SESSION_IDLE_S
from yt_playlist.library.listen_derive import ExitRules, classify_exit
from yt_playlist.rec import layers, rec_params


GENERATED_COMPLETION_WEIGHT = 0.5


def _queue(row):
    return (row.get('playlist_ytm_id') or '').removeprefix('RDAMPL')


def _playback(row):
    return row['account_id'], row['video_id'], _queue(row)


@dataclass
class _PlaybackProgress:
    play: dict
    at: float
    origin: float | None = None
    position: float = 0.
    spans: list[tuple[float, float]] = field(default_factory=list)
    paused: bool = False
    muted: bool = False
    elapsed: float = 0.
    pause_seen: bool | None = None
    ending: dict | None = None
    event_ids: list = field(default_factory=list)

    def observe(self, event):
        position, at = event['position'], event['at']
        if not self.paused and not self.muted:
            self.elapsed += at - self.at
        if position is None:
            position = self.position
        elif self.origin is None and event['kind'] == 'tick' and at - self.play['played_at'] <= EXACT_TOLERANCE_S:
            self.origin = position
        elif not self.paused and not self.muted:
            # A seek can advance the media clock instantly. Only credit progress that fits here.
            end = min(position, self.position + (at - self.at))
            if end > self.position:
                self.spans.append((self.position, end))
        self.at, self.position = at, position
        if event['kind'] == 'state' or event.get('paused') is not None:
            self.paused = event.get('playback_state') == 'paused' or event.get('paused') == 1
            self.pause_seen = bool(self.pause_seen or self.paused)
        if event.get('muted') is not None or event.get('tab_muted') is not None:
            self.muted = bool(event.get('muted') or event.get('tab_muted'))

    def reached_end(self, duration, rules):
        origin = self.origin or 0.
        if classify_exit(self.position - origin, duration, rules) != 'completion':
            return False
        # A rewind can cover the same position again. Merge those overlaps
        # before counting how much of the recording played.
        covered_until, listened = origin, 0.
        for start, end in sorted(self.spans):
            end = min(end, origin + duration)
            if end > covered_until:
                listened += max(0., end - max(start, covered_until))
                covered_until = end
        return listened >= rules.completion_ratio * duration

    def finish(self, event, rules):
        self.event_ids.append(event.get('id'))
        if self.ending and (self.ending['kind'] == 'next' or event['kind'] != 'next'):
            return
        duration = self.play.get('track_duration') or event['duration']
        audible = self.play.get('audible_s')
        seconds = self.elapsed if audible is None else min(audible, event['at'] - self.play['played_at'])
        result = classify_exit(seconds, duration, rules)
        if (result == 'completion' and event['kind'] != 'next' and audible is None
                and not self.reached_end(duration, rules)):
            result = 'unknown'
        if event.get('rating_advance'):
            result = 'rating_advance'
        elif event['kind'] == 'next' and result in ('partial', 'completion'):
            result = 'late_next'
        elif result == 'skip' and (event['kind'] in ('bye', 'ended') or event.get('continuation')):
            result = 'partial'
        self.ending = dict(kind=event['kind'], at=event['at'], response=result, seconds=seconds,
                           duration=duration, estimated=audible is None, event_id=event.get('id'))


def playback_responses(live, events, rules=ExitRules(), *, observed_through=None, requested=None):
    """One response per ordered live start, including starts with no known ending.

    For replay, supply the end of continuous observation and exact play IDs
    with verified recording requests. Missing request coverage stays unknown.
    """
    starts = iter(live)
    next_start = next(starts, None)
    ticks, active, results, latest = {}, {}, {}, {}
    for event in events:
        if observed_through is not None and event['at'] > observed_through:
            break
        key = _playback(event)
        while next_start is not None and next_start['played_at'] <= event['at']:
            signature, at = _playback(next_start), next_start['played_at']
            tick = ticks.get(signature)
            progress = _PlaybackProgress(next_start, at)
            if tick is not None and at - tick['at'] <= EXACT_TOLERANCE_S:
                progress.origin = progress.position = tick['position']
            active[signature] = progress
            results[next_start['id']] = progress
            latest[next_start['account_id']] = at
            next_start = next(starts, None)
        if event['kind'] == 'tick' and event['position'] is not None:
            ticks[key] = event
        progress = active.get(key)
        if progress is None or event['at'] - progress.play['played_at'] > SESSION_IDLE_S:
            continue
        following = latest[key[0]]
        if following > progress.play['played_at'] and event['at'] > following + 3:
            continue
        if progress.ending and event['at'] - progress.ending['at'] > 3:
            continue
        progress.observe(event)
        if event['kind'] in {'ended', 'track_exit', 'bye', 'next'}:
            progress.finish(event, rules)
    while next_start is not None and (observed_through is None or next_start['played_at'] <= observed_through):
        results[next_start['id']] = _PlaybackProgress(next_start, next_start['played_at'])
        next_start = next(starts, None)
    responses = {identity: dict(item.ending or {'response': 'unknown'}, paused=item.pause_seen,
                                event_ids=item.event_ids) for identity, item in results.items()}
    if observed_through is not None:
        _returns(results, responses, observed_through, requested)
    return responses


def _returns(results, responses, observed_through, requested):
    """Use confirmed individual requests only. Future outcomes never enter prior counts."""
    dates, counts, requests = {}, {}, {}
    for identity, progress in results.items():
        row = progress.play
        key = row['account_id'], row['identity_key']
        if requested is not None and identity in requested and key[1]:
            requests.setdefault(key, []).append(row['played_at'])
    for identity, progress in results.items():
        row = progress.play
        key = row['account_id'], row['identity_key']
        if not key[1]:
            continue
        days = dates.setdefault(key, set())
        prior = counts.get(key, 0)
        at = row['played_at']
        end = at + 7 * 86400
        times = requests.get(key, ())
        index = bisect_right(times, at)
        returned = index < len(times) and times[index] <= end
        responses[identity].update(prior_plays=prior, prior_dates=len(days), replay=prior > 0,
            requested_return=None if requested is None else identity in requested and prior > 0,
            return_7d=returned if returned or (requested is not None and observed_through >= end) else None)
        counts[key] = prior + 1
        if row.get('day'):
            days.add(row['day'])


def response_index(store, since, until, rules):
    """Index all callbacks of one listen by event ID for detached choice and skip reads."""
    start = since - SESSION_IDLE_S
    live = store.history.listening_window_plays(start, until, live_only=True)
    if not live:
        return {}
    events = store.player_events.completion_events(start - EXACT_TOLERANCE_S, until)
    outcomes = playback_responses(live, events, rules)
    return {identity: row for row in outcomes.values() for identity in row['event_ids']}


def radio_list_ids(store):
    """Find generated radio queues, including old ones with retained provenance."""
    saved = store.playlists.radio_playlist_ids()
    active = sorted(store.transient_radio_playlists.copy())
    return list(dict.fromkeys(playlist for playlist in saved + active if playlist))


def _on_air(row, radio):
    return row.get('on_air') or _queue(row) in radio


def generated_play(row, radio):
    return row.get('generated') and not _on_air(row, radio)


def exposure_subjects(response, artist):
    """A quick skip exposes the recording alone. Navigation and unknown outcomes expose nothing."""
    recording = ('recording', response['key'])
    if response['outcome'] == 'skip':
        return [recording]
    if response['outcome'] not in ('completion', 'partial', 'late_next'):
        return []
    subjects = [recording]
    if artist:
        subjects.append(('artist', artist))
    if response['release']:
        subjects.append(('release', response['release']))
    return subjects


def verified_completions(store, rows, now, radio, *, measurements=None):
    """Measure responses before deciding which starts can support preference."""
    # Local playback persists completion on the exact capture. It is the same
    # evidence as verified native progress, without requiring a YouTube source.
    rules = rec_params.exit_rules(store)
    completed = {str(row['id']): row['local_completed_at'] for row in rows
                 if (generated_play(row, radio) or measurements is not None) and row.get('local_completed_at') is not None
                 and row['local_completed_at'] <= now
                 and (not row.get('track_duration') or row.get('audible_s') is None or
                      classify_exit(row['audible_s'], row['track_duration'], rules) == 'completion')}
    live = [row for row in rows if row.get('live') and row.get('video_id')]
    generated = {row['id']: row['played_at'] for row in live if generated_play(row, radio)}
    if not generated and measurements is None:
        return completed
    start = live[0]['played_at'] if live and measurements is not None else min(generated.values(), default=None)
    events = store.player_events.completion_events(start - EXACT_TOLERANCE_S, now) if start is not None else ()
    responses = playback_responses(live, events, rules)
    completed.update((str(key), row['at']) for key, row in responses.items()
                     if key in generated and row['response'] == 'completion')
    if measurements is not None:
        releases = store.collection.preferred_album_ids({
            row['release_id'] for row in rows if row.get('release_id') and _origin(row) == 'album'})
        for row in rows:
            if not row.get('in_scope') or _on_air(row, radio):
                continue
            response = responses.get(row['id'])
            if response is None:
                if row.get('local_entry_id') is None:
                    continue
                response = {'response': 'completion' if str(row['id']) in completed else 'unknown'}
            values = {}
            outcome = response['response']
            resolved = outcome in ('skip', 'completion', 'partial', 'late_next', 'bounce')
            if resolved:
                values.update(complete=outcome == 'completion', early=outcome == 'skip')
                if response.get('kind'):
                    values['late'] = outcome == 'late_next'
            if response.get('paused') is True or (resolved and response.get('paused') is False):
                values['pause'] = response['paused']
            origin = _origin(row)
            measurements[row['id']] = dict(id=row['id'], account=row['account_id'], key=row['identity_key'],
                at=row['played_at'], day=row['day'], timezone=row.get('timezone'), origin=origin,
                release=releases.get(row.get('release_id')) if origin == 'album' else None,
                known_at=response.get('at', completed.get(str(row['id']), row['played_at'])),
                generated=bool(row.get('generated')), outcome=outcome, values=values, next=response.get('kind') == 'next')
    return completed


def _origin(row):
    if row.get('album_start') or _queue(row).startswith('OLAK5uy_'):
        return 'album'
    if row.get('generated'):
        return 'generated'
    if row.get('membership_ref_id') is not None:
        return 'playlist'
    # A missing queue also occurs on automatic transitions.
    return 'unknown'


def admit_play(row, radio, quarantined, completed):
    """Use the reconciled event ID for one occurrence, independent of its upload and reports."""
    if _on_air(row, radio):
        return None
    local = row.get('local_entry_id') is not None
    play = {name: row.get(name) for name in (
        'id', 'account_id', 'identity_key', 'played_at', 'day', 'timezone', 'live',
        'playlist_ytm_id', 'membership_ref_id', 'audible_s', 'track_duration')}
    play.update(origin=_origin(row),
                playback_source='local' if local else 'youtube' if row.get('video_id') else 'unknown',
                known_at=row['played_at'] if local or row.get('live') else None)
    if row.get('generated'):
        proof = completed.get(str(row['id']))
        if proof is None:
            return None
        play.update(weight=GENERATED_COMPLETION_WEIGHT, completed_at=proof, known_at=proof)
    elif row['identity_key'] in quarantined:
        return None
    return play


def handoff(window, rows):
    """Pass each admitted occurrence on exactly once, retaining its original onset."""
    stages = {'now': [], 'today': [], 'recent': []}
    for row in rows:
        account, at = row['account_id'], row['played_at']
        if at > window.now:
            continue
        stage = window.stage(at, account, live=row['live']) if row['day'] else 'recent'
        if stage is not None:
            stages[stage].append(row)
    return stages


def unpack(stages, since):
    rows = (row for stage in ('recent', 'today', 'now') for row in stages[stage] if row['played_at'] >= since)
    return sorted(rows, key=lambda row: (row['played_at'], row['id']))


def worker_plays(plays, responses):
    """Walk measured exits in the same episodes even when the start earned no play vote."""
    by_id = {row['id']: row for row in plays}
    for response in responses:
        identity = response['id']
        row = by_id.get(identity)
        if row is None or 'identity_key' not in row:
            row = dict(id=identity, account_id=response['account'], identity_key=response['key'],
                       played_at=response['at'], day=response['day'], response_only=True)
        by_id[identity] = dict(row, measurement=response)
    return sorted(by_id.values(), key=lambda row: (row['played_at'], row['id']))


def replay_page(reader, work, limit, radio, quarantined):
    """Read only history preceding the captured window, then resume from its admitted tail."""
    after = work['after']
    boundary = work['since']
    older = []
    if after[0] < boundary:
        older = reader.history.taste_replay_page(after, nextafter(boundary, -float('inf')), limit=limit)
    if older:
        # Match endings against subsequent starts even when a page splits a session.
        live = older
        if any(row['live'] or row.get('local_entry_id') is not None for row in older):
            last = older[-1]['played_at']
            following = reader.history.listening_window_plays(
                last, min(work['until'], last + SESSION_IDLE_S), live_only=True)
            live = older + [row for row in following if (row['played_at'], row['id']) > (last, older[-1]['id'])]
            work['completion_after'] = reader.player_events.latest_id()
        measured = {}
        proof = verified_completions(reader, live, min(work['until'], older[-1]['played_at'] + SESSION_IDLE_S),
                                     radio, measurements=measured)
        # Keep the cursor for rejected starts too. They can never become votes.
        admitted = [admit_play(row, radio, quarantined, proof) or
                    {'played_at': row['played_at'], 'id': row['id']} for row in older]
        older = worker_plays(admitted, [measured[r['id']] for r in older if r['id'] in measured])
    offset = work.get('offset', 0)
    return older + work['plays'][offset:offset + limit - len(older)]


def rating_page(reader, work, limit):
    after = work['ratings_after']
    if 'ratings' not in work:
        return reader.history.taste_rating_page(after, work['until'], limit=limit, timeline=True)
    older = []
    if after[0] < work['since']:
        older = reader.history.taste_rating_page(after, work['until'], limit=limit, timeline=True, before=work['since'])
    offset = work.get('rating_offset', 0)
    return older + work['ratings'][offset:offset + limit - len(older)]


def episode_page(reader, work, limit, radio, quarantined):
    """Reconstruct NOW episodes in event order, resuming at the same session across pages."""
    from yt_playlist.library.listening_window import playback_page

    plays = replay_page(reader, work, limit, radio, quarantined)
    ratings = rating_page(reader, work, limit)
    page = [(row, False) for row in plays] + [(row, True) for row in ratings]
    page.sort(key=lambda item: (item[0]['played_at'], item[1], item[0]['id']))
    sessions = {account: layers.PlaybackSession(account, *state)
                for account, state in work['sessions'].items()}
    before = work.get('activity_at', -float('inf'))
    episodes = []
    for row, rating in playback_page(reader, sessions, before, page[:limit], lambda item: item[0]['played_at']):
        at = row['played_at']
        work['activity_at'] = at
        if rating:
            work['ratings_after'] = [at, row['id']]
            if 'captured_ratings' in work:
                work['captured_ratings'].append(row)
            elif at >= work['since']:
                work['rating_offset'] = work.get('rating_offset', 0) + 1
            else:
                work['older_ratings'].append(row)
            if row.get('superseded_at') is not None:
                continue
        else:
            work['after'] = [at, row['id']]
            if at >= work['since']:
                work['offset'] = work.get('offset', 0) + 1
            elif 'measurement' in row:
                work['older_responses'].append(row['measurement'])
            if 'identity_key' not in row:
                continue
        account = str(row['account_id'])
        if rating:
            day = day_at(at, row['timezone'])
            session = sessions.get(account)
            episode = session.episode if session and at < session.expires_at else f'like:{account}:{day}'
        else:
            day = row['day']
            if not row.get('response_only'):
                work['latest_day'] = max(work.get('latest_day', ''), day)
            episode = layers.advance_session(sessions, {'account_id': account, 'at': at}).episode
        episodes.append((row, day, episode))
    work['sessions'] = {account: [state.started_at, state.last_at] for account, state in sessions.items()}
    return episodes, len(page) >= limit


def active_ratings(reader, work, page_size):
    """Check withdrawals against the captured ratings and only read older identities."""
    for row in work['captured_ratings']:
        if row.get('superseded_at') is None:
            yield str(row['account_id']), row['identity_key'], row['played_at']
    after = [-1, -1]
    while page := reader.history.taste_rating_page(
            after, work['until'], limit=page_size, active=True, before=work['since']):
        for row in page:
            yield str(row['account_id']), row['identity_key'], row['played_at']
        after = [page[-1]['played_at'], page[-1]['id']]


@dataclass
class Adjustments:
    since: float
    revisions: list
    steering: list
    feedback: list


def adjustments(reader, since, until, revisions, *, tail=None):
    """Keep the two halves together so a repeated request can straddle the cutoff."""
    if tail is not None and tail.revisions == revisions:
        before = nextafter(tail.since, -float('inf'))
        return Adjustments(since, revisions,
                           reader.player_events.steering_observations(since, before) + tail.steering,
                           reader.player_events.recommendation_feedback(since, before) + tail.feedback)
    return Adjustments(since, revisions, reader.player_events.steering_observations(since, until),
                       reader.player_events.recommendation_feedback(since, until))


def stage_inputs(radio, quarantined, rules=ExitRules()):
    return sha256(repr(('episodes-v7', rules, sorted(radio), sorted(quarantined))).encode()).hexdigest()


def play_inputs(store, through):
    """An advancing playback counter changes the live observation without changing a vote."""
    *facts, audible = store.history.taste_play_signature(through)
    return [*facts, store.collection.album_alias_revision()], audible


def advance(store, current, since, now, radio, quarantined, *, measurements=None):
    """Initialize once, then accept the tail. A correction invalidates the affected snapshot."""
    cutoff = current.get('through')
    signature = stage_inputs(radio, quarantined, rec_params.exit_rules(store))
    reusable = ('stages' in current and (measurements is None or 'responses' in current)
                and current['since'] <= since and cutoff <= now
                and current['eligibility'] == signature
                and play_inputs(store, cutoff) == (current['inputs'][1], current['audible']))
    after = current.get('completion_after')
    # Forward player events can only affect a still-open session. Older
    # proof or a local capture can correct an earlier start.
    refresh = since
    if reusable and after is not None:
        if store.history.local_completion_added(cutoff, now):
            reusable = False
        elif store.player_events.completion_evidence_added(after, cutoff, now):
            reusable = not store.player_events.completion_evidence_added(after, cutoff, cutoff)
            if reusable:
                refresh = max(since, cutoff - SESSION_IDLE_S)
        else:
            refresh = None
    elif reusable:
        refresh = None
    prior = unpack(current['stages'], since) if reusable else []
    if refresh is None:
        incoming = [] if now == cutoff else store.history.listening_window_plays(max(since, cutoff), now)
        incoming = [row for row in incoming if row['played_at'] > cutoff]
    else:
        prior = [r for r in prior if r['played_at'] < refresh]
        incoming = store.history.listening_window_plays(refresh, now)
    if measurements is not None and reusable:
        measurements.extend(row for row in current['responses']
                            if row['at'] >= since and (refresh is None or row['at'] < refresh))
    measured = {} if measurements is not None else None
    proof = verified_completions(store, incoming, now, radio, measurements=measured)
    if measurements is not None:
        measurements.extend(measured.values())
    pending = ((reusable and current.get('completion_after') is not None)
               or any(generated_play(row, radio) or row.get('live') or row.get('local_entry_id') is not None
                      for row in incoming))
    admitted = [play for row in incoming if (play := admit_play(row, radio, quarantined, proof)) is not None]
    return (prior + admitted, signature,
            store.player_events.latest_id() if pending else None)


def staged_plays(store, now):
    """One bounded intake for all live consumers, including before the first worker pass."""
    from yt_playlist.library.listening_window import listening_window

    def read():
        since = now - rec_params.get_param(store, 'recent_horizon_days') * 86400
        return handoff(listening_window(store, now), eligible_plays(store, since, now))

    return store.memoized_read(('listening-stages', now), read)


def recent_inputs(store, now, cutoff):
    """Retain day precision for imports. An exact observation owns its recording day."""
    from datetime import date, timedelta

    stages = staged_plays(store, now)
    exact = {(row['identity_key'], row['day']) for rows in stages.values() for row in rows}
    first = date.fromisoformat(day_at(cutoff, None)) - timedelta(days=1)
    last = date.fromisoformat(day_at(now, None)) + timedelta(days=1)
    excluded = set(radio_list_ids(store))
    quarantined = store.rec_eligibility.generated_only_keys()
    calendar = [row for row in store.history.recent_calendar_evidence(
                first.isoformat(), last.isoformat(), now, excluded)
                if row['identity_key'] not in quarantined and (row['identity_key'], row['day']) not in exact]
    return stages['recent'], calendar


def directed_inputs(store, now, cutoff):
    """Explicit responses are effective immediately. Keep their sign and original action time."""
    def read():
        events = [(at, direction, keys) for at, direction, keys in store.rec_signals.recent_mood_events()
                  if cutoff <= at <= now]
        likes = store.rec_model.recent_liked_with_ts(since=cutoff, until=now)
        skips = [(key, at) for key, at in store.player_events.recent_skips_with_ts(cutoff) if at <= now]
        return events, likes, skips
    return store.memoized_read(('directed-inputs', now, cutoff), read)


def eligible_plays(store, since, now, *, quarantined=None, radio=None):
    """Share the worker's dated observations with live and prepared scoring."""
    def read():
        published = store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
        current = published.get('current', {})
        excluded = set(radio_list_ids(store)) if radio is None else radio
        generated = store.rec_eligibility.generated_only_keys() if quarantined is None else quarantined
        return advance(store, current, since, now, excluded, generated)[0]
    return store.memoized_read(('staged-plays', since, now), read)
