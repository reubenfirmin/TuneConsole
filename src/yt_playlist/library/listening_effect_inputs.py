"""Capture existing scorer inputs for the Now / Today explanation."""
from yt_playlist.composition import listening_composition
from yt_playlist.rec import group_learning, group_viz, listening_effects, score_weights
from yt_playlist.repos import live_group_queries


def read(store, now, head, *, include_effects=True):
    result = group_viz.listening_windows(store, now, head)
    observed = listening_composition.observed_layer_plays(store, now)
    accepted = listening_composition.layer_plays(store, now)
    heard = observed.current.keys() | observed.today.keys()
    members = live_group_queries.member_keys(store.conn, heard) if head else {}
    mixes = {window: {'rows': [], 'active': result['active'] == window,
                     'superseded': window == 'session' and result['active'] == 'now'}
             for window in ('now', 'session')}
    if head and include_effects and result['active']:
        current, today = group_viz.group_readings(store, now, head)
        source, shares, gain = group_viz.group_prior_source(store, current[0], today[0])
        mixes = listening_effects.mix_effects(head, group_learning.current_state(store, head, now),
            score_weights.group_preferences(store, head, now, prior=({}, 0.)), source, shares, gain)
        # Representatives can move after a definition was written. Show current
        # members only, using the same central Library scope as serving.
        representatives = {key for effect in mixes.values() for row in effect['rows'] for key in row['keys']}
        current_members = live_group_queries.member_keys(store.conn, representatives)
        for effect in mixes.values():
            for row in effect['rows']:
                row['keys'] = [key for key in row['keys'] if current_members.get(key) == row['id']]

    for window, events, evidence in (('now', observed.current, accepted.current),
                                      ('session', observed.today, accepted.today)):
        mix = mixes[window]
        # Today's display includes active listening, even though only earlier
        # plays supply the fallback. A handoff is not a missing completion.
        counted = evidence if window == 'now' else {**evidence, **accepted.current}
        result[window].update(
            compared=include_effects,
            unmatched=len(events.keys() & evidence.keys() - members.keys()),
            unfinished=len(events.keys() - counted.keys()),
            songs=listening_effects.listening_details(events, counted, members,
                active=mix['active'], superseded=mix['superseded'], enabled=result[window]['enabled'],
                minimum=result['minimum'], has_groups=head is not None, current=counted.keys() - evidence.keys()),
            mixes=mix,
        )
    return result
