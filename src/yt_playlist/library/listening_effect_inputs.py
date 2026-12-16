"""Capture existing scorer inputs for the Now / Today explanation."""
from yt_playlist.composition import listening_composition
from yt_playlist.rec import embedding_vectors, group_learning, group_viz, listening_effects, rec_params, scoring, score_weights, taste_context
from yt_playlist.rec.eligibility import home_exclusions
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

    ranking = {window: [] for window in ('now', 'session')}
    # Capture each serving space once, then isolate its additive NOW/TODAY terms.
    # Do not infer song-ranking activity from the availability of group matches.
    if heard and include_effects:
        allowed = set(store.rec_query.library_keys()) - home_exclusions(store, None, now)
        content_generation = store.rec_model.content_generation()
        for label, space, taste_for, options in (
            ('Listening patterns', embedding_vectors.load_vectors(store),
             lambda: taste_context.playlist_taste(store, now=now), {}),
            ('Musical sound', embedding_vectors.load_content_vectors(store, snapshot=content_generation),
             lambda: taste_context.content_taste(store, snapshot=content_generation, now=now),
             {'content_only': True, 'content_listening': True, 'content_snapshot': content_generation}),
        ):
            keys, matrix, index = space
            if matrix is None:
                continue
            current, today = listening_composition.track_tilts(store, now, matrix, index)
            if current is None and today is None:
                for window in ranking:
                    ranking[window].append({'label': label, 'total': len(allowed & index.keys()),
                        'moved': 0, 'adjusted': False, 'up': [], 'down': [], 'deduplicated': False})
                continue
            taste = taste_for()
            if not taste:
                continue
            components = scoring.personalized_track_components(store, taste, matrix, index, now, **options)
            weights = score_weights._axis_weights_for(store, keys, now=now)
            effects = listening_effects.rank_effects(keys, components, weights, allowed,
                cap=rec_params.get_param(store, 'axis_weight_cap'))
            for window in ranking:
                ranking[window].append({'label': label, **effects[window],
                    'deduplicated': window == 'session' and current is not None})

    for window, events, evidence in (('now', observed.current, accepted.current),
                                      ('session', observed.today, accepted.today)):
        mix = mixes[window]
        # Present one example list in each direction across the two serving
        # scorers. A song can move in both spaces; use its larger rank change.
        by_key = {}
        for source in ranking[window]:
            for direction in ('up', 'down'):
                for row in source[direction]:
                    candidate = {**row, 'reason': source['label'], 'direction': direction}
                    prior = by_key.get(row['key'])
                    if prior is None or abs(row['before'] - row['after']) > abs(prior['before'] - prior['after']):
                        by_key[row['key']] = candidate
        moves = {direction: sorted((row for row in by_key.values() if row['direction'] == direction),
            key=lambda row: (-abs(row['before'] - row['after']), row['after'], row['key']))[:3]
            for direction in ('up', 'down')}
        result[window].update(
            compared=include_effects,
            unmatched=len(events.keys() & evidence.keys() - members.keys()),
            unfinished=len(events.keys() - evidence.keys()),
            songs=listening_effects.listening_details(events, evidence, members,
                active=mix['active'], superseded=mix['superseded'], enabled=result[window]['enabled'],
                minimum=result['minimum'], has_groups=head is not None),
            mixes=mix, rankings=ranking[window], moves=moves,
        )
    return result
