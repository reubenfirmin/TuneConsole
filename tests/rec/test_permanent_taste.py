from dataclasses import replace
from contextlib import closing

import pytest

from tests.group_support import publish_current, recordings
from yt_playlist.composition import playback_feedback
from yt_playlist.composition.store import Store
from yt_playlist.core.rec_model_policy import CHOICE_SUPPORT_SURFACE, PERMANENT_SURFACE, PERMANENT_WORK
from yt_playlist.library import mix_listening
from yt_playlist.composition import taste_reading_composition
from yt_playlist.rec import group_learning, permanent_taste, rec_params, transient

DAY = 86400


def test_graduation_requires_a_live_window_and_keeps_an_earned_one():
    def weight(units):
        return permanent_taste.reading(permanent_taste.graduate(units, 30, through='2026-09-30'))['weight']

    units = {'2026-06-01': ['a', 1.], '2026-06-05': ['b', .25]}
    assert weight({**units, '2026-07-01': ['c', .25]}) == 1.
    assert weight({**units, '2026-06-30': ['c', .25]}) > 1.
    assert weight({**units, '2026-06-30': ['c', .25, {'known_day':'2026-07-02'}]}) == 1.
    assert weight({**units, '2026-06-30': ['a', .25]}) == 1.
    assert weight({**units, '2026-06-30': ['c', .25],
                   '2026-08-01': ['d', 1., {'direction': -1, 'at': 1}]}) == 1.


@pytest.mark.parametrize('page_size', [1, 32])
def test_history_cannot_graduate_expired_plays_or_withdrawn_ratings(store, page_size):
    account = store.accounts.upsert_account('listener', None, True)
    key = _track(store, 'dated', 'Song', 'Dated', 'rock')
    at = 25 * DAY + 43200
    for day in (0, 1, 61):
        store.history.record_play_event(account, key, 'dated', at+day*DAY, source_timezone='UTC')
    store.tracks.record_item_ratings(account, {'dated':'LIKE'}, source='api', now=at+61*DAY+30)
    axis = 'artist:Dated'
    assert axis not in _complete(store, at+62*DAY, page_size)['weights']
    for day in (63, 64):
        store.history.record_play_event(account, key, 'dated', at+day*DAY, source_timezone='UTC')
    assert _complete(store, at+65*DAY, page_size)['weights'][axis] > 1.
    store.tracks.record_item_ratings(account, {'dated':'INDIFFERENT'}, source='api', now=at+67*DAY)
    permanent_taste.prepare(store, at+68*DAY, page_size=page_size)
    assert axis not in store.rec_proposals.get_proposals(PERMANENT_SURFACE)['weights']
    result = _complete(store, at+68*DAY, page_size)
    assert axis not in result['weights']
    assert all(e['source'] != 'Like' for e in result['evidence'][axis])


def test_three_separate_dislikes_can_establish_a_negative_preference(store):
    account = store.accounts.upsert_account('listener', None, True)
    for day in range(3):
        video = f'no-{day}'
        _track(store, video, video, 'No', 'rock')
        store.tracks.record_item_ratings(account, {video:'DISLIKE'}, source='api', now=(25+day)*DAY)
    result = _complete(store, 30*DAY, page_size=1)
    assert result['weights']['artist:No'] < 1.
    assert result['facets']['artist:No']['direction'] == -1


def test_late_metadata_cannot_qualify_a_new_facet_after_dormancy(store):
    account = store.accounts.upsert_account('listener', None, True)
    key = _track(store, 'late', 'Late', 'Artist', 'rock')
    start = 25 * DAY + 3600
    for day in range(3):
        store.history.record_play_event(account, key, 'late', start + day * DAY, source_timezone='UTC')
    store.tracks.record_item_ratings(account, {'late': 'LIKE'}, source='api', now=start + 2 * DAY + 1)
    first = _complete(store, start + 3 * DAY)
    assert first['weights']['artist:Artist'] > 1
    _complete(store, start + 70 * DAY)
    track = store.tracks.track_ids_for_videos(['late'])['late']
    store.tracks.set_track_genre(track, 'techno')
    # Another observation triggers a replay with the changed metadata.
    _track(store, 'other', 'Other', 'Elsewhere', 'rock')
    store.tracks.record_item_ratings(account, {'other': 'LIKE'}, source='api', now=start + 71 * DAY)
    updated = _complete(store, start + 72 * DAY)
    assert updated['weights']['artist:Artist'] > 1
    assert 'genre:techno' not in updated['weights']


def _track(store, video, title, artist, genre):
    track = store.tracks.upsert_track(video, title, artist)
    store.tracks.set_track_genre(track, genre)
    return store.tracks.identity_key_for_video(video)


def _complete(store, until, page_size=2):
    for _ in range(30):
        if not permanent_taste.prepare(store, until, page_size=page_size):
            return store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    raise AssertionError('Listener replay did not finish')


@pytest.mark.parametrize('generated,days', [(False, 6), (True, 12)])
def test_independent_returns_without_ratings_or_curated_playlists(file_backed_store, generated, days):
    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    key = _track(store, 'solo', 'Song', 'Solo', 'rock')
    start = 50 * DAY + 43200
    queue = 'PLMIX' if generated else 'OLAK5uy_album'
    if generated:
        store.playlists.upsert_playlist(account, queue, 'Generated mix', 1, 'mix', start)
        store.playlists.mark_generated_playlist(queue)
    axis = 'artist:Solo'
    for i in range(days):
        at = start + i * DAY
        store.history.record_play_event(account, key, 'solo', at, playlist_ytm_id=queue, source_timezone='UTC')
        if generated:
            store.player_events.record_player_event(account, 'ended', 'solo', 180, 180, queue, None, at + 180)
        if i == days - 2:
            pending = _complete(store, at + 240)
            assert axis not in pending['weights']
            assert pending['facets'][axis]['reason'] == 'net support'
    learned = _complete(store, at + DAY)
    assert learned['weights'][axis] > 1.
    assert learned['facets'][axis]['deliberate_days'] == 0
    assert learned['facets'][axis]['support'] == 1.5
    votes = learned['evidence'][axis]
    assert {event['origin'] for event in votes} == {'generated' if generated else 'album'}
    assert len({event['play_id'] for event in votes}) == len(votes) == days
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        assert _complete(reopened, at + 2 * DAY, 1)['evidence'][axis] == votes
        rec_params.set_param(reopened, 'permanent_fade_days', 10)
        quiet = at + 40 * DAY
        assert _complete(reopened, quiet)['weights'][axis] == learned['weights'][axis]
        other = _track(reopened, 'other', 'Other', 'Elsewhere', 'jazz')
        reopened.history.record_play_event(account, other, 'other', quiet, source_timezone='UTC')
        changed = _complete(reopened, quiet + 60)
        assert changed['weights'][axis] - 1 == pytest.approx((learned['weights'][axis] - 1) / 2)


def test_guest_burst_and_brief_exploration_remain_temporary(store):
    account = store.accounts.upsert_account('listener', None, True)
    start = 50 * DAY + 43200
    for i in range(18):
        key = _track(store, str(i), f'Song {i}', 'Dylan', 'rock')
        store.history.record_play_event(account, key, str(i), start + i * 180, source_timezone='UTC')
    jazz = _track(store, 'jazz', 'Blue', 'Jazz trio', 'jazz')
    for i in range(3):
        store.history.record_play_event(account, jazz, 'jazz', start + i * DAY, source_timezone='UTC')
    now = start + 3 * DAY
    reading = _complete(store, now, 8)
    assert reading['facets']['artist:Dylan']['days'] == 1
    assert reading['facets']['artist:Jazz trio']['days'] == 3
    assert not reading['weights']
    recent = transient.facet_leans(store, now)
    weight = rec_params.get_param(store, 'play_transient_w')
    assert 0 < recent['artist:Dylan'] < weight < recent['artist:Jazz trio']
    rec_params.set_param(store, 'recent_horizon_days', 7)
    assert transient.facet_leans(store, now + DAY)['artist:Jazz trio'] < recent['artist:Jazz trio']
    assert not transient.facet_leans(store, now + 8 * DAY)
    assert not _complete(store, now + 8 * DAY, 8)['weights']


def test_live_and_history_use_disjoint_ranges_and_configured_thresholds(store, monkeypatch):
    account = store.accounts.upsert_account('listener', None, True)
    key = _track(store, 'solo', 'Song', 'Solo', 'rock')
    now = 60 * DAY + 43200
    for age in (40, 30, 2, 1):
        store.history.record_play_event(account, key, 'solo', now - age * DAY, source_timezone='UTC')
    rec_params.set_param(store, 'permanent_days', 2)
    rec_params.set_param(store, 'permanent_support', 1.)
    rec_params.set_param(store, 'permanent_play', .5)
    history = type(store.history)
    original = history.taste_replay_page
    cutoffs = []

    def inspect(repo, after, until, **kwargs):
        cutoffs.append(until)
        return original(repo, after, until, **kwargs)

    monkeypatch.setattr(history, 'taste_replay_page', inspect)
    ranges = {'steering_observations': [], 'recommendation_feedback': []}
    events = type(store.player_events)
    for name, calls in ranges.items():
        def capture(repo, start, end, *, method=getattr(events, name), calls=calls):
            calls.append((start, end))
            return method(repo, start, end)
        monkeypatch.setattr(events, name, capture)
    result = _complete(store, now, 1)
    assert cutoffs and max(cutoffs) < now - 30 * DAY
    for calls in ranges.values():
        older, current = sorted(calls)
        assert older[1] < current[0] == now - 30 * DAY
        assert current[1] == now
    assert result['facets']['artist:Solo']['required_days'] == 2
    assert result['weights']['artist:Solo'] > 1.
    assert len(result['evidence']['artist:Solo']) == 4


def test_rating_reversal_and_withdrawal_remain_cleared_after_replay_and_restart(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    _track(store, 'vote', 'Song', 'Voted', 'rock')
    _track(store, 'synced', 'Other', 'Synced', 'rock')
    axis = 'artist:Voted'
    at = 20 * DAY
    store.tracks.record_item_ratings(account, {'synced': 'LIKE'}, source='sync', now=at)
    for index, (status, expected) in enumerate([('LIKE', ['Like']), ('DISLIKE', ['Dislike']),
                                                 ('INDIFFERENT', [])]):
        now = at + index * DAY
        store.tracks.record_item_ratings(account, {'vote': status}, source='api', now=now)
        projection = _complete(store, now + 10, 1)
        assert [item['source'] for item in projection['evidence'].get(axis, [])] == expected
        assert 'artist:Synced' not in projection['evidence']
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        projection = _complete(reopened, now + DAY, 1)
        assert axis not in projection['weights']
        assert not projection['evidence'].get(axis)
        assert 'artist:Synced' not in projection['evidence']


def test_withdrawing_a_graduated_song_choice_clears_it_during_replay(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    key = _track(store, 'request', 'Request', 'Requested', 'rock')
    other = _track(store, 'other', 'Other', 'Other', 'jazz')
    now = 40 * DAY
    for offset in range(10):
        store.history.record_play_event(account, other, 'other', now - (offset + 1) * DAY, source_timezone='UTC')
    votes = {f'1970-02-0{index}': [f'choice-{index}', 1.] for index in range(1, 4)}
    store.rec_proposals.put_proposals(CHOICE_SUPPORT_SURFACE,
        {'version': 'before', 'tracks': {key: votes}}, now)
    axis = 'artist:Requested'
    assert _complete(store, now)['weights'][axis] > 1.
    votes.pop('1970-02-03')
    store.rec_proposals.put_proposals(CHOICE_SUPPORT_SURFACE,
        {'version': 'after', 'tracks': {key: votes}}, now + 1)
    permanent_taste.prepare(store, now + 1, page_size=1)
    current = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    assert axis not in current['weights']
    assert len(current['evidence'][axis]) == 2
    assert axis not in _complete(store, now + 1)['weights']


def test_stage_handoffs_retain_one_onset_and_only_fetch_the_tail(file_backed_store, monkeypatch):
    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    key = _track(store, 'stage', 'Stage', 'Stages', 'rock')
    at = 30 * DAY + 3600
    store.history.record_play_event(account, key, 'stage', at, source_timezone='UTC')
    first = _complete(store, at + 10)['current']
    stages = first['stages']
    assert [len(stages[s]) for s in ('now', 'today', 'recent')] == [1, 0, 0]
    onset = stages['now'][0]
    history = type(store.history)
    original = history.listening_window_plays
    reads = []

    def observe(repo, since, until):
        reads.append(since)
        return original(repo, since, until)

    monkeypatch.setattr(history, 'listening_window_plays', observe)
    earlier = _complete(store, at + 12 * 3600)['current']
    assert earlier['stages'] == {'now': [], 'today': [onset], 'recent': []}
    recent = _complete(store, at + DAY)['current']
    assert recent['stages'] == {'now': [], 'today': [], 'recent': [onset]}
    assert reads == [first['through'], earlier['through']]


def test_restartable_baseline_uses_real_dates_and_independent_support(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    rock = _track(store, 'rock', 'Rock song', 'Rock artist', 'rock')
    techno = _track(store, 'techno', 'Techno song', 'Techno artist', 'techno')
    start = 20 * DAY
    now = start + 22 * DAY
    store.rec_model.set_weight('artist:Legacy', 2., now=start)
    store.rec_model.set_weight('genre:blocked', 0., lo=0., now=start)

    for index in range(3):
        store.history.record_play_event(account, rock, 'rock', start + 3600 + 300 * index, source_timezone='UTC')
    store.tracks.record_item_ratings(account, {'rock': 'LIKE'}, source='api', now=start + 4300)
    for days in (1, 8, 15):
        at = start + days * DAY + 3600
        assert store.history.record_play_event(account, techno, 'techno', at, source_timezone='UTC')
        assert not store.history.record_play_event(account, techno, 'techno', at, source_timezone='UTC')
    for days in (2, 9, 16):
        store.history.record_play_event(account, rock, 'rock', start + days * DAY + 3600, context_choice=True)
    store.tracks.record_item_ratings(account, {'techno': 'LIKE'}, source='api', now=start + 8 * DAY + 3610)

    assert permanent_taste.prepare(store, now, page_size=2)
    current = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    assert current['partial']
    assert current['weights']['artist:Techno artist'] > 1.
    assert store.rec_model.baseline_weights(now)['artist:Legacy'] > 1.
    # Current learning serves immediately alongside the previous fallback while
    # historical catch-up retains its own checkpoint.
    store.history.record_play_event(account, techno, 'techno', start + 21 * DAY + 3600)
    result = _complete(store, now)
    assert result['facets']['artist:Techno artist']['days'] == 4
    assert result['facets']['artist:Rock artist']['days'] == 1
    assert 'artist:Rock artist' not in result['weights']
    assert result['weights']['artist:Techno artist'] > 1.
    votes = result['evidence']['artist:Techno artist']
    assert len(votes) == 4
    assert {vote['key'] for vote in votes} == {techno}
    assert sum(vote['amount'] for vote in votes) == result['facets']['artist:Techno artist']['support']
    assert [vote['at'] for vote in votes if vote['source'] == 'Like'] == [start + 8 * DAY + 3610]
    expected = {**result['weights'], 'genre:blocked': 0.}
    assert store.rec_model.baseline_weights(now) == expected
    assert store.rec_model.baseline_weights(now + 300 * DAY) == expected
    idle = _complete(store, now + 300 * DAY)
    assert idle['weights'] == result['weights']
    assert not any(idle['current']['stages'].values())
    assert 'artist:Rock artist' not in idle['facets']
    assert store.rec_model.weight_records()['artist:Legacy']['weight'] == 2.


def test_recent_preserves_day_precision_and_removes_the_exact_play_shadow(store):
    account = store.accounts.upsert_account('listener', None, True)
    now = 20 * DAY + 300
    older = 'day evidence|artist'
    exact = 'exact evidence|artist'
    store.history.record_history_plays(account, now, [(older, 'yesterday'), (exact, 'today')], source_timezone='UTC')
    store.history.record_play_event(account, exact, None, now - 60, source_timezone='UTC')
    plays = dict(transient.recent_sources(store, now)[1])
    assert exact not in plays
    assert dict(transient.recent_sources(store, now + DAY)[1])[exact] == now - 60
    assert isinstance(plays[older], transient.DatedPlay)
    assert plays[older].day == '1970-01-20'
    assert plays[older].age(now) == DAY
    assert plays[older].confidence < 1.


@pytest.mark.parametrize('ending_already_recorded', [False, True])
def test_generated_completions_add_weak_dated_support_after_publication(file_backed_store, ending_already_recorded):
    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    recording = _track(store, 'techno', 'Techno song', 'Techno artist', 'techno')
    queue = 'PLMIX'
    start = 20 * DAY + 3600.
    store.playlists.upsert_playlist(account, queue, 'Generated mix', 1, 'mix', start)
    store.playlists.mark_generated_playlist(queue)
    store.tracks.record_item_ratings(account, {'techno': 'LIKE'}, source='api', now=start)
    store.history.record_play_event(account, recording, 'techno', start + DAY, source_timezone='UTC')

    def play(at):
        store.history.record_play_event(account, recording, 'techno', at,
                                        playlist_ytm_id=queue, source_timezone='UTC')

    def finish(at):
        store.player_events.record_player_event(account, 'ended', 'techno', 180, 180, queue, None, at + 180)

    play(start + 2 * DAY)
    store.player_events.record_player_event(account, 'track_exit', 'techno', 8, 180, queue, None,
                                            start + 2 * DAY + 8)
    play(start + 3 * DAY)  # A bare start supplies no support.
    first, second = start + 4 * DAY, start + 5 * DAY
    play(first)
    finish(first)
    play(second)
    if ending_already_recorded:
        finish(second)
    cutoff = second + 90
    axis = 'artist:Techno artist'
    before = _complete(store, cutoff)
    assert before['facets'][axis]['support'] == 1.375
    assert axis not in before['weights']
    if not ending_already_recorded:
        finish(second)
    after = _complete(store, second + 200)
    assert after['facets'][axis]['days'] == 4
    assert after['facets'][axis]['support'] == 1.5
    assert after['weights'][axis] > 1.
    completed = [vote for vote in after['evidence'][axis] if vote['source'] == 'Completed generated play']
    assert {vote['at'] for vote in completed} == {first, second}
    assert {vote['amount'] for vote in completed} == {.125}
    assert all(vote['day'] == vote['vote_day'] for vote in completed)

    assert store.history.import_listening_events(account, [(recording, 'techno', second)],
                                                 source_timezone='UTC') == (0, 0)
    store.history.record_history_plays(account, second + 200, [(recording, 'Today')], source_timezone='UTC')
    assert _complete(store, second + 220)['evidence'][axis] == after['evidence'][axis]

    # A verified deliberate choice during this playback replaces its weaker vote.
    choice_day = completed[0]['day']
    store.rec_proposals.put_proposals(CHOICE_SUPPORT_SURFACE, {
        'version': 'one-confirmed-choice',
        'tracks': {recording: {choice_day: (f'{account}:{second}', 1.)}},
    }, second + 230)
    learned = _complete(store, second + 230)
    evidence = taste_reading_composition.read(store, 'facet_evidence', axis, learned['through'])['events']
    assert [(vote['source'], vote['amount']) for vote in evidence if vote['vote_day'] == choice_day] == [
        ('Track choice', 1.)]
    assert learned['facets'][axis]['days'] == 4
    assert learned['facets'][axis]['support'] == 2.375


@pytest.mark.parametrize('late_completion', [False, True])
def test_completed_generated_local_play_adds_permanent_taste_support(
        file_backed_store, tmp_path, monkeypatch, late_completion):
    from uuid import uuid4

    from fastapi.testclient import TestClient

    from tests.web.test_local_playback_prototype import wait_for_identification
    from yt_playlist.library import local_audio_files
    from yt_playlist.web.app import create_app

    store = file_backed_store
    folder = tmp_path / 'music'
    folder.mkdir()
    (folder / 'Local song.mp3').write_bytes(b'local audio fixture')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {
        'title': 'Local song', 'artist': 'Local artist', 'album': 'Local album',
        'original_tags': {'stream': {}, 'container': {'genre': 'Rock', 'date': '2002'}},
        'duration': 180,
    })
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(folder)}).status_code == 200
        wait_for_identification(app)
    source, = store.tracks.local_sources.local_playback_sources()
    key = source['identity_key']
    facets = transient.facets_for(store, [key])
    assert facets['artist:Local artist'] == [key]
    assert facets['era:2000'] == [key]
    genre_axes = [axis for axis in facets if axis.startswith('genre:')]
    assert genre_axes
    at = 20 * DAY + 3600.
    capture, reference = str(uuid4()), str(uuid4())
    assert store.history.repository.record_local_listen(source['local_id'], capture, reference,
                                                        180., True, not late_completion, at, 'UTC')
    if late_completion:
        assert 'artist:Local artist' not in _complete(store, at + 100)['evidence']
        assert store.history.repository.record_local_listen(source['local_id'], capture, reference,
                                                            180., True, True, at + 180, 'UTC')
    from yt_playlist.library.listening_evidence import eligible_plays
    play, = eligible_plays(store, at - 1, at + 200)
    assert (play['identity_key'], play['playback_source'], play['origin']) == (key, 'local', 'generated')
    assert play['audible_s'] == 180.
    assert play['known_at'] == (at + 180 if late_completion else at)
    learned = _complete(store, at + 200)
    axis = 'artist:Local artist'
    assert axis in learned['evidence']
    assert [(vote['source'], vote['amount']) for vote in learned['evidence'][axis]] == [
        ('Completed generated play', .125)]
    assert learned['evidence'][axis][0]['at'] == at
    for facet in ('era:2000', *genre_axes):
        assert [(vote['source'], vote['amount']) for vote in learned['evidence'][facet]] == [
            ('Completed generated play', .125)]
    assert store.history.repository.record_local_listen(source['local_id'], capture, reference,
                                                        180., True, True, at + 190, 'UTC')
    assert _complete(store, at + 220)['evidence'][axis] == learned['evidence'][axis]

    from yt_playlist.repos import radio_provenance
    account = store.accounts.upsert_account('listener', None, True)
    playlist = store.playlists.upsert_playlist(account, 'PLradio', 'On Air', 1, 'radio', at + 250)
    with store._lock, store.conn:
        radio_provenance.remember(store.conn, 'PLradio', account)
    assert store.history.repository.record_local_listen(source['local_id'], str(uuid4()), str(uuid4()),
        180., True, True, at + DAY, 'UTC', playlist_id=playlist)
    assert eligible_plays(store, at + 250, at + DAY) == []
    assert _complete(store, at + DAY)['evidence'][axis] == learned['evidence'][axis]


def test_listening_learns_the_exact_group_across_taste_layers(file_backed_store, monkeypatch):
    store = file_backed_store
    monkeypatch.setattr('yt_playlist.library.listening_window.machine_timezone', lambda: 'UTC')
    start = 20 * DAY + 3600
    account = store.accounts.upsert_account('listener', None, True)
    corpus, subjects = [], [[], []]
    for index, character in enumerate((0., 1.)):
        for number, template in enumerate(recordings([('techno', 12, character)])):
            video = f'group-{index}-{number}'
            key = _track(store, video, video, video, 'techno')
            corpus.append(replace(template, key=key))
            subjects[index].append((key, video))
    from yt_playlist.repos import live_group_queries
    head = publish_current(store, corpus, now=start)
    members = live_group_queries.member_keys(store.conn)
    by_version = {group['group_id']: group for group in head['groups']}
    heard, generated = [by_version[members[tracks[0][0]]] for tracks in subjects]
    assert heard['group_id'] != generated['group_id']
    assert (heard['size'], heard['families']) == (generated['size'], generated['families'])
    heard_axis = f"group:{heard['group_id']}"
    generated_axis = f"group:{generated['group_id']}"

    def visit(at):
        for index, tracks in enumerate(subjects):
            for order, (key, video) in enumerate(tracks[:4]):
                assert store.history.record_play_event(account, key, video, at + 180 * order,
                    context_choice=bool(index), source_timezone='UTC')

    def assert_mix_prefers_heard(at):
        mix_listening.prepare(store, at)
        assert mix_listening.group_prior(store, head, at)[0] == {}
        allocation = group_learning.mix_allocation(store, head, at)
        assert allocation[heard['group_id']] > allocation[generated['group_id']]
        assert group_learning.current_allocation(store, head, at) == pytest.approx(allocation)

    visit(start)
    store.tracks.record_item_ratings(account, {subjects[0][0][1]: 'LIKE'}, source='api', now=start + 600)
    tomorrow = start + DAY
    one_day = _complete(store, tomorrow, page_size=12)
    assert one_day['facets'][heard_axis]['days'] == 1
    assert heard_axis not in one_day['weights']
    assert generated_axis not in one_day['facets']
    assert_mix_prefers_heard(tomorrow)
    assert mix_listening.recent_group_leans(store, tomorrow)[heard_axis] > 0.
    assert generated_axis not in mix_listening.recent_group_leans(store, tomorrow)

    for day in (7, 14):
        visit(start + day * DAY)
    quiet = start + (15 + rec_params.get_param(store, 'recent_horizon_days')) * DAY
    learned = _complete(store, quiet, page_size=12)
    assert learned['weights'][heard_axis] > 1.
    assert learned['facets'][heard_axis]['days'] == 3
    assert generated_axis not in learned['facets']
    assert_mix_prefers_heard(quiet)
    assert heard_axis not in mix_listening.recent_group_leans(store, quiet)

    progress = taste_reading_composition.read(store, 'learning_progress', quiet)
    group_rows = next(card['rows'] for card in progress['groups'] if card['title'] == 'Music groups')
    assert any(row['facet'] == heard_axis and row['name'] == heard['name'] and row['weight'] > 1.
               for row in group_rows)


def test_forward_plays_leave_the_replay_cutoff_in_place(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    track = _track(store, 'techno', 'Techno song', 'Techno artist', 'techno')
    other = _track(store, 'encore', 'Encore', 'Techno artist', 'techno')
    start = 20 * DAY
    for days in range(1, 6):
        store.history.record_play_event(account, track, 'techno', start + days * DAY, source_timezone='UTC')
    store.tracks.record_item_ratings(account, {'techno': 'LIKE'}, source='api', now=start + DAY + 30)
    previous = _complete(store, start + 3 * DAY, page_size=2)
    assert previous['weights']['artist:Techno artist'] > 1.

    cutoff = start + 6 * DAY - 600
    assert permanent_taste.prepare(store, cutoff, page_size=2)
    for page in range(1, 4):
        now = start + 6 * DAY + page * 180
        key, video = (track, 'techno') if page % 2 else (other, 'encore')
        assert store.history.record_play_event(account, key, video, now)
        assert permanent_taste.prepare(store, now, page_size=2)
        if page < 3:
            assert store.rec_proposals.get_proposals(PERMANENT_WORK)['until'] == cutoff
            published = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
            assert published['current']['through'] == now
            assert published['facets']['artist:Techno artist']['days'] == 6
            assert store.rec_model.baseline_weights(now)['artist:Techno artist'] > previous['weights']['artist:Techno artist']

    first = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    assert first['through'] == cutoff
    assert first['facets']['artist:Techno artist']['days'] == 6
    current = _complete(store, now, page_size=2)
    assert current['through'] == now
    assert current['facets']['artist:Techno artist']['days'] == 6


def test_replay_restarts_if_an_earlier_play_moves_past_the_cutoff(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    track = _track(store, 'techno', 'Techno song', 'Techno artist', 'techno')
    start = 20 * DAY
    for days in range(1, 4):
        store.history.record_play_event(account, track, 'techno', start + days * DAY, source_timezone='UTC')
    cutoff = start + 4 * DAY
    assert permanent_taste.prepare(store, cutoff, page_size=1)
    assert store.rec_proposals.get_proposals(PERMANENT_WORK)['after'][0] == start + DAY

    # A correction removes a row from the completed portion without changing the total count.
    store.conn.execute('UPDATE play_events SET played_at=?,day=? WHERE account_id=? AND played_at=?',
                       (cutoff + DAY, '1970-01-26', account, start + DAY))
    store.conn.commit()
    result = _complete(store, cutoff, page_size=1)
    assert result['facets']['artist:Techno artist']['days'] == 2


@pytest.mark.parametrize('page_size', [1, 2, 8])
@pytest.mark.parametrize('close_before_like', [False, True])
def test_midnight_like_strengthens_the_playback_episode_across_replay_pages(
        store, page_size, close_before_like):
    account = store.accounts.upsert_account('listener', None, True)
    track = _track(store, 'techno', 'Techno song', 'Techno artist', 'techno')
    midnight = 20 * DAY
    for at in (midnight - 300, midnight + 300, midnight + DAY + 300):
        store.history.record_play_event(account, track, 'techno', at, source_timezone='UTC')
    if close_before_like:
        store.player_events.record_player_event(account, 'bye', 'techno', 30, 300, None, '{}', midnight + 330)
    store.tracks.record_item_ratings(account, {'techno': 'LIKE'}, source='api', now=midnight + 360)

    result = _complete(store, midnight + 2 * DAY, page_size=page_size)
    for axis in ('genre:techno', 'artist:Techno artist'):
        facet = result['facets'][axis]
        assert facet['deliberate_days'] == 1
        assert facet['days'] == (3 if close_before_like else 2)
        assert facet['support'] == (1.5 if close_before_like else 1.25)
        assert (axis in result['weights']) == close_before_like
        like = next(vote for vote in result['evidence'][axis] if vote['source'] == 'Like')
        assert like['at'] == midnight + 360
        assert (like['day'] == like['vote_day']) == close_before_like


def test_replay_uses_audible_continuity_between_distant_plays(store):
    account = store.accounts.upsert_account('listener', None, True)
    track = _track(store, 'techno', 'Techno song', 'Techno artist', 'techno')
    midnight = 20 * DAY
    for at in (midnight - 4 * 3600, midnight + 300, midnight + DAY + 300):
        store.history.record_play_event(account, track, 'techno', at, source_timezone='UTC')
    for at in range(midnight - 4 * 3600 + 900, midnight + 300, 900):
        store.player_events.record_player_event(account, 'tick', 'techno', 30, 300, None, '{}', at)
    store.tracks.record_item_ratings(account, {'techno': 'LIKE'}, source='api', now=midnight + 360)

    result = _complete(store, midnight + 2 * DAY, page_size=1)
    assert result['facets']['artist:Techno artist']['days'] == 2
    assert result['facets']['artist:Techno artist']['support'] == 1.25
    assert 'artist:Techno artist' not in result['weights']


@pytest.mark.parametrize('published', [False, True])
def test_replay_revisits_independence_after_recovering_player_activity(file_backed_store, monkeypatch, published):
    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    key = _track(store, 'techno', 'Techno song', 'Techno artist', 'techno')
    midnight = 20 * DAY
    now = midnight + 2 * DAY
    for at in (midnight - 1200, midnight + 1200, midnight + DAY + 1200):
        store.history.record_play_event(account, key, 'techno', at, source_timezone='UTC')
    store.tracks.record_item_ratings(account, {'techno': 'LIKE'}, source='api', now=midnight + 1260)
    if published:
        assert _complete(store, now)['facets']['artist:Techno artist']['days'] == 3
    else:
        for _ in range(2):
            assert permanent_taste.prepare(store, now, page_size=1)
        assert store.rec_proposals.get_proposals(PERMANENT_WORK)['after'][0] == midnight + 1200

    event = {'kind': 'tick', 'videoId': 'techno', 'position': 1200, 'duration': 2700,
             'paused': False, 'muted': False, 'volume': 100}
    playback_feedback.capture(store, 'player', account, event, midnight)
    # Keep the observation pending once after SQL projection.
    with monkeypatch.context() as patch:
        patch.setattr(store.playback_feedback, 'acknowledge_observation', lambda _capture: None)
        assert playback_feedback.drain(store, limit=1) == 1
    assert playback_feedback.drain(store) == 1
    assert len(store.player_events.playback_activity(midnight, midnight)) == 1

    for at in (now - 60, now - 30, now):
        # Forward ticks can arrive before each page without resetting it.
        store.player_events.record_player_event(account, 'tick', 'techno', 30, 300, None, '{}', at)
        assert permanent_taste.prepare(store, now, page_size=1)
    result = _complete(store, now, page_size=1)
    assert result['facets']['artist:Techno artist']['days'] == 2
    assert result['facets']['artist:Techno artist']['support'] == 1.25
    assert 'artist:Techno artist' not in result['weights']
    # A forward frame after the last replayed observation leaves this result current.
    store.player_events.record_player_event(account, 'tick', 'techno', 30, 300, None, '{}', now + 60)
    assert not permanent_taste.prepare(store, now + 60, page_size=1)
    assert store.rec_proposals.get_proposals(PERMANENT_SURFACE) == result

    for surface in (PERMANENT_SURFACE, PERMANENT_WORK):
        store.rec_proposals.put_proposals(surface, {}, now)
    chronological = _complete(store, now, page_size=1)
    assert result['facets'] == chronological['facets']
    assert result['weights'] == chronological['weights']
