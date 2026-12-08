from yt_playlist.composition import playback_feedback
from yt_playlist.rec import choice_evidence as choices


def drain(store):
    while playback_feedback.drain(store, limit=128):
        pass


def test_recorded_mix_lanes_genres_and_radio_changes_use_the_selected_menus(store):
    for lane, genre, at in [('wheelhouse', 'House', 100), ('fresh', 'Jazz', 120),
                            ('fresh', 'Jazz', 140)]:
        oid = choices.issue(store, 'mixes', [
            {'id': lane, 'intent': lane, 'label': lane, 'genres': [genre]}], at,
            context={}, opportunity_id=f'mix-{at}')
        choices.respond(store, oid, 'choice', at + 1, option_id=lane)
    seed = choices.issue(store, 'radio', [
        {'id': 'seed', 'intent': 'seed', 'tracks': [{'video_id': 'seed', 'genre': 'House'}]}],
        200, context={}, episode_id='radio-session', opportunity_id='seed-menu')
    choices.respond(store, seed, 'choice', 201, option_id='seed')
    choices.respond(store, seed, 'start', 202, option_id='seed', details={'video_id': 'seed'})
    choices.respond(store, seed, 'experience', 203, option_id='seed',
                    details={'video_id': 'next', 'continuation': True})
    switch = choices.issue(store, 'radio', [
        {'id': 'old', 'intent': 'direction', 'active': True,
         'tracks': [{'video_id': 'old', 'genre': 'House'}]},
        {'id': 'new', 'intent': 'direction', 'active': False,
         'tracks': [{'video_id': 'new', 'genre': 'Jazz'}]}],
        210, context={}, episode_id='radio-session', opportunity_id='switch-menu')
    choices.respond(store, switch, 'choice', 211, option_id='new')
    choices.respond(store, switch, 'start', 212, option_id='new', details={'video_id': 'new'})

    drain(store)
    patterns = choices.compile_report(store, 220)['patterns']
    assert [(row['name'], row['count']) for row in patterns['mixes']['lanes']] == [
        ('Wheelhouse', 1), ('From your catalog', 0), ('Fresh', 2), ('Comfort', 0)]
    assert patterns['mixes']['genres'] == [
        {'name': 'jazz', 'count': 2}, {'name': 'house', 'count': 1}]
    assert patterns['radio'] == {'changes': 1, 'tracks': 3, 'percent': 50,
        'transitions': [{'source': 'House', 'destination': 'Jazz', 'count': 1}],
        'sources': [{'name': 'House', 'count': 1}],
        'destinations': [{'name': 'Jazz', 'count': 1}],
        'recent': [{'source': 'House', 'destination': 'Jazz'}]}

    choices.respond(store, switch, 'withdraw', 221,
                    details={'action_id': f'{switch}:choice:new'})
    drain(store)
    assert choices.compile_report(store, 222)['patterns']['radio']['changes'] == 0


def test_changed_from_and_to_genres_recur_without_repeating_pairs():
    from yt_playlist.rec.choice_patterns import summarize

    actions = []
    pairs = [('House', 'Jazz'), ('HOUSE', 'Pop'), ('Techno', 'jazz'),
             (None, 'JAZZ'), ('House', None), ('Jazz', 'Jazz')]
    for index, (source, destination) in enumerate(pairs):
        options = [
            {'id': 'old', 'active': True, 'tracks': [{'genre': source}]},
            {'id': 'new', 'intent': 'direction', 'tracks': [{'genre': destination}]}]
        actions.append({'offer': {'format': 'radio', 'options': options},
                        'option': options[1], 'choice': {'at': index, 'id': str(index)}})

    radio = summarize(list(reversed(actions)), [], {})['radio']
    assert radio['changes'] == 6 and radio['percent'] == 100
    assert sorted((row['name'].casefold(), row['count']) for row in radio['sources']) == [
        ('house', 3), ('jazz', 1), ('techno', 1)]
    assert sorted((row['name'].casefold(), row['count']) for row in radio['destinations']) == [
        ('jazz', 4), ('pop', 1)]
    assert all(row['count'] == 1 for row in radio['transitions'])
    # Chronology, not Counter tie order, determines the examples.
    assert [(row['source'].casefold(), row['destination'].casefold()) for row in radio['recent']] == [
        ('techno', 'jazz'), ('house', 'pop'), ('house', 'jazz')]


def test_no_recorded_choices_has_no_genre_patterns():
    from yt_playlist.rec.choice_patterns import summarize

    radio = summarize([], [], {})['radio']
    assert radio['percent'] is None
    assert radio['sources'] == radio['destinations'] == radio['recent'] == []
