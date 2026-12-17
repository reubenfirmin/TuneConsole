import pytest

from yt_playlist.composition import playback_feedback
from yt_playlist.core.rec_model_policy import CHOICE_SUPPORT_SURFACE, PERMANENT_SURFACE
from yt_playlist.rec import choice_attribution, choice_evidence, choice_learning, measurement
from yt_playlist.rec import permanent_taste, rec_params, score_weights
from yt_playlist.rec import search_choices


def drain(store):
    while playback_feedback.drain(store, limit=128):
        pass


def test_search_requires_a_real_selection_and_matching_song_for_playback_credit(store):
    store.tracks.upsert_track('song', 'Song', 'Artist')
    recording = store.tracks.recording_for_source('song')
    key = store.tracks.identity_key_for_video('song')
    option = dict(id=str(recording), recording_id=recording)
    shown = choice_evidence.issue(store, 'search', [option], 100, context={})
    choice_evidence.respond(store, shown, 'visible', 101, visible=[str(recording)])
    drain(store)
    choice_evidence.compile_report(store, 102)
    assert choice_learning.contexts(store, 102) == []
    selected = search_choices.choose(store, recording, 'click', 103)
    drain(store)
    choice_evidence.compile_report(store, 104)
    context, = choice_learning.contexts(store, 104)
    assert (context['format'], context['option_id'], context['keys']) == ('search', str(recording), [key])
    assert not store.rec_proposals.get_proposals(CHOICE_SUPPORT_SURFACE)['tracks']
    for _ in range(2):
        search_choices.played(store, selected, {'recordingId': recording, 'videoId': 'song'}, 105)
    drain(store)
    report = choice_evidence.compile_report(store, 106)
    assert report['formats']['search']['starts'] == 1
    support = store.rec_proposals.get_proposals(CHOICE_SUPPORT_SURFACE)['tracks']
    assert list(support) == [key] and len(support[key]) == 1
    choice_evidence.respond(store, selected, 'withdraw', 107, details={'action_id': selected + ':choice'})
    drain(store)
    choice_evidence.compile_report(store, 108)
    assert choice_learning.contexts(store, 108) == []
    assert not store.rec_proposals.get_proposals(CHOICE_SUPPORT_SURFACE)['tracks']


def test_choice_snapshot_keeps_only_alternatives_visible_before_click_and_deduplicates_receipt():
    menu = [{'id': 'hidden'}, {'id': 'pick', 'label': 'Mix'}, {'id': 'later'}]
    offers = {key: dict(id=key, at=1, options=menu, format='mixes') for key in ('a', 'b')}
    rows = [dict(id=key + kind + str(at), at=at, opportunity_id=key, kind=kind, option_id='pick',
                 visible=[value], details={'receipt_id': 'one-click'})
            for key in offers for kind, value, at in
            [('visible', 'pick', 2), ('choice', 'pick', 3), ('visible', 'later', 4)]]
    action, = choice_attribution.actions(offers, rows, 100)
    assert action['alternatives'] == [(2, menu[1])]


@pytest.mark.parametrize('format', ['albums', 'mixes', 'radio'])
@pytest.mark.parametrize('legacy_context', [False, True], ids=['ordinary', 'legacy-context'])
def test_confirmed_choice_uses_one_episode_in_taste(store, format, legacy_context):
    day = 86400
    at = 20 * day + 600
    account = store.accounts.upsert_account('listener', None, True)
    track = store.tracks.upsert_track('video', 'Song', 'Artist')
    store.tracks.set_track_genre(track, 'techno')
    key = store.tracks.identity_key_for_video('video')
    option = {'id': 'chosen', 'tracks': [{'video_id': 'video', 'key': key}], 'genres': ['techno']}
    context = {'comparison': {'run_id': 17, 'arm': 'incumbent'}} if legacy_context else {}
    observed = choice_evidence.issue(store, format, [option], at, context=context, episode_id='episode')
    unanswered = choice_evidence.issue(store, format, [option], at, context=context, episode_id='unanswered')
    for offer in (observed, unanswered):
        choice_evidence.respond(store, offer, 'visible', at + 1, visible=['chosen'])
    drain(store)
    choice_evidence.compile_report(store, at + 2)
    assert choice_learning.contexts(store, at + 2) == []

    chosen_at, start_at = at + 3, at + 4
    choice_evidence.respond(store, observed, 'choice', chosen_at, option_id='chosen', action_id='deliberate')
    store.history.record_play_event(account, key, 'video', start_at, context_choice=True, source_timezone='UTC')
    measurement.record_action(store, 'start', start_at, keys=[key], event_id='same-play')
    for identity in ('start', 'duplicate-start'):
        choice_evidence.respond(store, observed, 'start', start_at, option_id='chosen', action_id=identity,
            details={'receipt_id': 'same-play', 'video_id': 'video', 'account_id': account})
    choice_evidence.respond(store, observed, 'experience', at + 100, option_id='chosen',
        details={'kind': 'ended', 'position': 96, 'duration': 96, 'start_at': start_at})
    choice_evidence.respond(store, observed, 'experience', at + 3600, option_id='chosen',
        action_id='follow-on', details={'video_id': 'automatic', 'continuation': True})
    drain(store)
    choice_evidence.compile_report(store, at + 3601)
    assert len(store.history.play_events_since(0)) == 1
    assert store.history.play_events_since(0, taste_only=True) == []

    ledger = store.rec_ledger.evidence()
    offers = {offer['id']: offer for offer in ledger.records('opportunity')}
    assert 'comparison' not in offers[observed]
    responses = choice_attribution.observed_responses(ledger.records('response'), at + 3601)
    decision, = choice_attribution.actions(offers, responses, 6 * 3600)
    assert decision['choice']['id'] == 'deliberate'
    assert decision['choice']['source'] == 'live' and decision['choice']['precision'] == 'exact'
    assert decision['offer']['episode_id'] == 'episode'
    assert sum(row['kind'] == 'start' for row in decision['outcomes']) == 1

    assert decision['alternatives'] == [(1, decision['option'])]
    if format == 'radio':
        assert choice_learning.contexts(store, at + 101) == []
        permanent_taste.prepare(store, at + 3601)
        assert not store.rec_proposals.get_proposals(PERMANENT_SURFACE)['facets']
        return
    for now, layer in ((at + 101, 'now'), (at + 3601, 'session'), (at + day, 'recent')):
        interest, = choice_learning.contexts(store, now)
        assert interest['choice_action_id'] == 'deliberate' and interest['at'] == chosen_at
        assert interest['days'] == interest['episodes'] == interest['episode_support'] == 1
        assert [name for name, weight in interest['layer_weights'].items() if weight > 0] == [layer]
    permanent_taste.prepare(store, at + 3601)
    baseline = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    if format == 'albums':
        assert not baseline['facets']
    else:
        assert baseline['facets']['genre:techno']['days'] == 1
        assert baseline['facets']['genre:techno']['support'] == 1
    assert baseline['weights'] == {}

def test_outcome_stays_with_original_choice_after_reselecting_the_same_option(store):
    oid = choice_evidence.issue(store, 'albums', [{'id': 'record'}], 100, context={})
    for identity, at in (('first', 101), ('second', 103)):
        choice_evidence.respond(store, oid, 'choice', at, option_id='record', action_id=identity)
    choice_evidence.respond(store, oid, 'start', 102, option_id='record', action_id='onset',
                           details={'choice_action_id': 'first'})
    choice_evidence.respond(store, oid, 'experience', 104, option_id='record', action_id='continuation',
                           details={'start_at': 102, 'video_id': 'next', 'continuation': True})
    choice_evidence.respond(store, oid, 'experience', 105, option_id='record', action_id='ending',
                           details={'start_at': 104, 'kind': 'ended'})
    drain(store)
    ledger = store.rec_ledger.evidence()
    offers = {oid: ledger.get('opportunity', oid)}
    responses = choice_attribution.observed_responses(ledger.records('response'), 106)
    first, second = choice_attribution.actions(offers, responses, 100)
    assert [row['id'] for row in first['outcomes']] == ['onset', 'continuation', 'ending']
    assert second['outcomes'] == []

    choice_evidence.respond(store, oid, 'withdraw', 107, details={'action_id': 'first'})
    drain(store)
    responses = choice_attribution.observed_responses(ledger.records('response'), 108)
    second, = choice_attribution.actions(offers, responses, 100)
    assert second['outcomes'] == []


@pytest.mark.parametrize('close_at_midnight', [False, True])
@pytest.mark.parametrize('format', ['albums', 'mixes'])
def test_verified_choices_share_graduation_support_with_organic_playback(store, close_at_midnight, format):
    day = 86400
    midnight = 20 * day
    account = store.accounts.upsert_account('listener', None, True)
    track = store.tracks.upsert_track('video', 'Song', 'Artist')
    store.tracks.set_track_genre(track, 'techno')
    key = store.tracks.identity_key_for_video('video')
    store.history.record_play_event(account, key, 'video', midnight - 600, source_timezone='UTC')
    if close_at_midnight:
        store.player_events.record_player_event(account, 'bye', 'video', 300, 300, None, '{}', midnight)

    option = {'id': 'chosen', 'tracks': [{'video_id': 'video', 'key': key}], 'genres': ['techno']}
    starts = (midnight - 300, midnight + 300, midnight + day + 300)
    for index, at in enumerate(starts):
        offer = choice_evidence.issue(store, format, [option], at - 3, context={})
        choice_evidence.respond(store, offer, 'visible', at - 2, visible=['chosen'])
        choice_evidence.respond(store, offer, 'choice', at - 1, option_id='chosen', action_id=f'choice-{index}')
        store.history.record_play_event(account, key, 'video', at, source_timezone='UTC', context_choice=True)
        choice_evidence.respond(store, offer, 'start', at, option_id='chosen',
            details={'video_id': 'video', 'account_id': account})

    drain(store)
    now = starts[-1] + 5
    report = choice_evidence.compile_report(store, now)
    assert report['formats'][format]['starts'] == 3
    interest, = choice_learning.contexts(store, now)
    expected_units = 3 if close_at_midnight else 2
    assert interest['days'] == interest['episodes'] == expected_units
    assert interest['sustained'] == close_at_midnight
    assert sum(w > 0 for w in interest["layer_weights"].values()) == 1
    later, = choice_learning.contexts(store, now + day)
    assert bool(later["layer_weights"]["saved"]) == close_at_midnight
    permanent_taste.prepare(store, now)
    baseline = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    if format == 'albums':
        assert baseline['facets']['genre:techno']['support'] == .25
        assert not baseline['weights']
        return
    assert baseline['facets']['genre:techno']['support'] == expected_units
    assert ('genre:techno' in baseline['weights']) == close_at_midnight
    if format == 'mixes' and close_at_midnight:
        axis = 'genre:techno'
        recent = score_weights.facet_preferences(store, now + day)
        assert recent.recent[axis] > 0
        expired = now + (rec_params.get_param(store, 'recent_horizon_days') + 1) * day
        permanent_only = score_weights.facet_preferences(store, expired)
        assert permanent_only.weights[axis] == baseline['weights'][axis] > 1
        assert axis not in permanent_only.recent


@pytest.mark.parametrize('format', ['albums', 'mixes'])
def test_new_one_off_choices_preserve_standing_context_and_withdrawal(store, format):
    day = 86400
    first = 20 * day + 600
    account = store.accounts.upsert_account('listener', None, True)
    store.tracks.upsert_track('heard', 'Track', 'Artist')
    key = store.tracks.identity_key_for_video('heard')
    option = {'id': 'standing', 'genres': ['techno'], 'tracks': [{'key': key, 'video_id': 'heard'}]}
    for index in range(3):
        at = first + index * day
        menu = choice_evidence.issue(store, format, [option], at, context={})
        action = 'standing-' + str(index)
        choice_evidence.respond(store, menu, 'choice', at + 1, option_id='standing', action_id=action)
        store.history.record_play_event(account, key, 'heard', at + 2, context_choice=True, source_timezone='UTC')
        choice_evidence.respond(store, menu, 'start', at + 2, option_id='standing',
                                details={'video_id': 'heard', 'account_id': account})

    drain(store)
    quiet = first + (rec_params.get_param(store, 'recent_horizon_days') + 5) * day
    choice_evidence.refresh_report(store, quiet)
    original, = choice_learning.contexts(store, quiet)
    assert original['layer_weights']['saved'] == rec_params.get_param(store, 'choice_saved_w')
    assert original['layer_weights']['recent'] == 0

    for index in range(130):
        at = quiet + index * 30 + 1
        other = f'one-off-{index}'
        offer = choice_evidence.issue(store, 'albums', [{'id': other}], at, context={})
        choice_evidence.respond(store, offer, 'choice', at + 1, option_id=other)
    drain(store)
    now = quiet + 2 * day
    choice_evidence.refresh_report(store, now)
    reading = {row['option_id']: row for row in choice_learning.contexts(store, now)}
    assert reading['standing']['layer_weights'] == original['layer_weights']
    assert reading['one-off-129']['layer_weights']['recent'] > 0
    assert reading['one-off-129']['layer_weights']['saved'] == 0
    assert len(reading) == 129
    if format == 'albums':
        published = store.rec_proposals.get_proposals('choice_interests')
        assert published['album_track_days']['standing'] == {key: 3}

    choice_evidence.respond(store, menu, 'withdraw', now + 1, details={'action_id': action})
    drain(store)
    choice_evidence.refresh_report(store, now + 2)
    assert 'standing' not in {row['option_id'] for row in choice_learning.contexts(store, now + 2)}
