"""Prepare recurring NOW asynchronously from the existing evidence and publication owners."""
from collections import defaultdict
from heapq import nlargest

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.core.recurring_choice_contract import CONTEXT_POLICY, MAX_GROUP_FACETS, SCHEMA, SURFACE
from yt_playlist.library.listening_evidence import eligible_plays
from yt_playlist.library.listening_window import choice_timezone
from yt_playlist.rec import group_viz, layers, musical_character, rec_params, recurring_choice_fit, recurring_choices
from yt_playlist.rec import recurring_listening_fit
from yt_playlist.rec import recurring_vibe_selections
from yt_playlist.repos import live_group_queries
from yt_playlist.util import genre_catalog


def _listening_inputs(store, now):
    return [*store.prepared_content.counters(), store.player_events.latest_id(),
            store.player_events.steering_revision(now) or 0]


def listening_changed(store, previous, now, *, inputs=None):
    old = previous.get('listening_inputs')
    inputs = _listening_inputs(store, now) if inputs is None else inputs
    return (old is None or len(old) != len(inputs) or old[:2] != inputs[:2]
            or old[3] != inputs[3] or old[2] > inputs[2]
            # An already-recorded exit can become eligible as the replay's
            # time window advances, without the latest event ID changing.
            or store.player_events.completion_evidence_added(old[2], previous['at'], now))


def prepare(store, now):
    ledger = store.rec_ledger.evidence()
    watermark = ledger.generation()
    head = group_viz.prepared(store, shared=True)
    timezone = choice_timezone(store)
    previous = (recurring_choices.publication(store) or {}).get('document', {})
    # Keep positions from before either replay reads its evidence. A later
    # listening snapshot must not mark a choice missed by the earlier Vibe
    # read as consumed. Choices after this replay's time belong to a later pass.
    inputs = _listening_inputs(store, now)
    source = {'schema': SCHEMA, 'watermark': watermark, 'generation': None, 'timezone': timezone,
              'context_policy': CONTEXT_POLICY,
              'audio_version': musical_character.VERSION, 'taxonomy_version': genre_catalog.REVISION}
    if (all(previous.get(key) == value for key, value in source.items())
            and previous['at'] <= now < previous['expires_at']
            and not listening_changed(store, previous, now, inputs=inputs)):
        return
    half_life = rec_params.get_param(store, 'choice_halflife_d')
    since = now - 4 * half_life * recurring_choice_fit.DAY
    horizon = rec_params.get_param(store, 'choice_attribution_h') * 3600
    responses = ledger.records('response')
    if any(row['at'] > now for row in responses):
        # This opaque ledger position includes responses beyond our replay
        # cutoff. Keep the prior position until a later pass can consume them;
        # publishing the completed, time-bounded calculation is still useful.
        source['watermark'] = previous.get('watermark', 'legacy')
    responses = [row for row in responses if since <= row['at'] <= now]
    identities = {row['opportunity_id'] for row in responses if row['kind'] == 'choice'}
    offers = []
    for identity in identities:
        check_cancellable_work()
        offer = ledger.get('opportunity', identity)
        if offer is not None:
            offers.append(offer)
    rows = recurring_choice_fit.observations(offers, responses, now, attribution=horizon, since=since)
    vibe_rows = recurring_vibe_selections.observations(store, since, now)
    rows['home_vibe'] = vibe_rows
    fits = {decision: recurring_choice_fit.fit(choices, now=now, half_life=half_life)
            for decision, choices in rows.items()}
    fits['home_vibe'] = recurring_vibe_selections.fit(vibe_rows, now=now, half_life=half_life)
    live_checks = {decision: recurring_choice_fit.live_check(choices)
                   for decision, choices in rows.items()}
    with store.read_view(pinned=True, preparation=True) as reader:
        plays = _listening_observations(reader, since, now, timezone)
        listening = recurring_listening_fit.fit(plays, now=now, half_life=half_life)
        facets = _mix_facets(reader, fits['mix_card'], fits['home_vibe'], listening) if head else {}
    check_cancellable_work()
    # Publish useful completed work even while grooming, choices and listening
    # continue. Moving input revisions must never discard this replay. Retain
    # the captured inputs so a later pass can incorporate the newer evidence.
    # The outer transaction preserves the previous report if publication fails.
    @finalizer
    def publish():
        with store._lock, store.conn.atomic():
            store.rec_proposals.put_proposals(SURFACE, {**source, 'at': now,
                'expires_at': now + recurring_choice_fit.DAY, 'decisions': fits, 'mix_facets': facets,
                'listening_inputs': inputs, 'listening': listening, 'live_checks': live_checks,
                'vibe_selections': {'choices': len(vibe_rows), 'days': len({row.day for row in vibe_rows}),
                                    'developing': recurring_vibe_selections.developing(vibe_rows)}}, now)
    publish()
    # An arrival asks the existing worker for another pass after publication;
    # it cannot veto saving the result that has just finished.
    return ledger.generation() != source['watermark']


def _listening_observations(store, since, now, timezone):
    rows = eligible_plays(store, since, now)
    if not rows:
        return []
    keys = list(dict.fromkeys(row['identity_key'] for row in rows))
    genres, years = store.rec_query.track_genres_and_decades(keys)
    axes = store.genres.feature_axes(genres.values())
    profiles = musical_character.load(store, keys)
    cues = {key: recurring_choices.track_cues({'genre': genres.get(key), 'year': years.get(key),
                                               'musical': profiles.get(key)}, axes) for key in keys}
    start = rows[0]['played_at'] - layers.SESSION_IDLE_S
    activity = iter(sorted(store.history.live_play_activity(start, now)
                           + store.player_events.playback_activity(start, now), key=layers.playback_order))
    event = next(activity, None)
    # A generated play becomes available at its verified exit. Earlier plays
    # can only condition the current one if they were already eligible then.
    by_availability = iter(sorted(rows, key=lambda row: row.get('completed_at', row['played_at'])))
    earlier = next(by_availability, None)
    sessions, recent, days = {}, defaultdict(dict), {}
    result = []
    for row in rows:
        check_cancellable_work()
        account, at = row['account_id'], row['played_at']
        while event is not None and event['at'] < at:
            layers.advance_session(sessions, event)
            event = next(activity, None)
        while earlier is not None and earlier.get('completed_at', earlier['played_at']) < at:
            tracks = recent[earlier['account_id']]
            key = earlier['identity_key']
            if key not in tracks or tracks[key]['played_at'] < earlier['played_at']:
                tracks[key] = earlier
            earlier = next(by_availability, None)
        day_start, day_end = days.get(account, (0, 0))
        if not day_start <= at < day_end:
            day_start, day_end = days[account] = layers.calendar_window(at, timezone)
        session = sessions.get(account)
        started = session.started_at if row['live'] and session and at < session.expires_at else None
        relevant = recent[account]
        history = [play for play in relevant.values() if play['played_at'] >= day_start
                   or (started is not None and play['live'] and play['played_at'] >= started)]
        # Old tracks outside both windows can no longer affect the replay.
        recent[account] = {play['identity_key']: play for play in history}
        last = nlargest(2, history, key=lambda play: (play['played_at'], play['id']))
        trajectory = [axes.get(genres.get(play['identity_key']), (None, None))[0] for play in reversed(last)]
        captured = recurring_choices.context(at, timezone, started_at=started,
            previous_at=last[0]['played_at'] if last else None, trajectory=trajectory,
            play_count=sum(started is not None and play['live'] and play['played_at'] >= started for play in history))
        episode = (account, started if started is not None else captured['day'])
        result.append(recurring_listening_fit.Play(captured['day'], at, row.get('completed_at', at),
            episode, captured['contexts'], cues[row['identity_key']], row.get('weight', 1.)))
    return result


def _mix_facets(store, *reports):
    """Resolve learned sound and era cues against current group representatives off-request."""
    directions = {cue for report in reports for estimate in report['contexts'].values() for key in estimate['effects']
                  for cue in (key, *estimate['aliases'].get(key, ()))}
    wanted = {cue.split('/')[-1] for cue in directions if '/' in cue or not cue.startswith(('genre:', 'family:'))}
    if not wanted:
        return {}
    definitions = live_group_queries.definitions(store.conn)
    groups = sorted((group for group in definitions
                     if group.get('rep_keys')),
                    key=lambda group: -group['size'])[:MAX_GROUP_FACETS]
    representatives = {group['group_id']: group['rep_keys'][0] for group in groups}
    keys = list(dict.fromkeys(representatives.values()))
    profiles = (store.musical_profiles.by_keys(keys)
                if any(not cue.startswith('era:') for cue in wanted) else {})
    years = store.modes.years_for(keys) if any(cue.startswith('era:') for cue in wanted) else {}
    axes = store.genres.feature_axes({label for group in groups for label, _ in group.get('genres', ())})
    facets = {}
    for group in groups:
        check_cancellable_work()
        identity = group['group_id']
        key = representatives[identity]
        sound = recurring_choices.track_cues({'musical': musical_character.compact(profiles.get(key), provenance=False),
                                             'year': years.get(key)}, {})
        genres = recurring_choices.group_cues(group, axes)
        cues = {cue: sound[cue] for cue in wanted & sound.keys() & directions}
        for cue in directions:
            genre, separator, dimension = cue.partition('/')
            if separator and genre in genres and dimension in sound:
                cues[cue] = min(genres[genre], sound[dimension])
        if cues:
            facets[identity] = cues
    return facets
