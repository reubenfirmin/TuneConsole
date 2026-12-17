import pytest

from yt_playlist.composition import playback_feedback
from yt_playlist.library import listening_evidence as evidence
from yt_playlist.rec import choice_evidence, rec_params


def play(identity, at=100, account=1, queue='q', **extra):
    return dict(id=identity, played_at=at, account_id=account, video_id='v', identity_key='song',
                playlist_ytm_id=queue, track_duration=100, **extra)


def event(at, position, kind='track_exit', account=1, queue='q', **extra):
    return dict(id=at, account_id=account, video_id='v', playlist_ytm_id=queue, at=at,
                kind=kind, position=position, duration=200, **extra)


@pytest.mark.parametrize('seconds, expected', [(1, 'bounce'), (12, 'skip'), (58, 'partial'), (90, 'completion')])
def test_measured_time_and_source_duration_override_seeks_and_retry(seconds, expected):
    result = evidence.playback_responses([play(1, audible_s=seconds)], [event(200, 198), event(201, 199)])
    assert result[1]['response'] == expected
    assert not result[1]['estimated'] and result[1]['event_id'] == 200


def test_pause_unmatched_sources_unknowns_and_delayed_exit():
    live = [play(1), play(2, account=2), play(3, at=195, queue='other'), play(4, at=300)]
    events = [event(110, 10, 'state', paused=True), event(180, 10, 'state', paused=False),
              event(197, 90), event(198, 90, queue='unrelated'), event(199, 1, queue='other'),
              event(200, 100, account=2)]
    rows = evidence.playback_responses(live, events)
    assert rows[1]['paused'] and rows[1]['estimated'] and rows[1]['seconds'] == 27
    assert rows[1]['response'] == 'skip'
    assert rows[2]['response'] == 'completion' and rows[2]['paused'] is None
    assert rows[3]['event_id'] == 199 and rows[4]['response'] == 'unknown'
    assert evidence.playback_responses(live, [event(199, 99)])[1]['response'] == 'unknown'


def test_next_precedence_and_automatic_advances():
    def response(*events):
        return evidence.playback_responses([play(1)], events)[1]['response']
    assert response(event(150, 50), event(151, None, 'next')) == 'late_next'
    assert response(event(110, 10, 'next', rating_advance=True), event(111, 11)) == 'rating_advance'
    assert response(event(110, 10, continuation=True)) == 'partial'
    assert response(event(110, 10, 'ended')) == 'partial'
    assert response(event(110, 10, 'bye')) == 'partial'
    assert response(event(110, 95, 'tick'), event(200, 100)) == 'unknown'


def test_independent_dates_replays_and_full_return_window():
    day = 86400
    live = [play(1, day='one'), play(2, 500, day='one'), play(3, day, day='two'),
            play(4, 2 * day, day='three'), play(5, 3 * day, account=2, day='four')]
    def observe(now):
        return evidence.playback_responses(live, [], observed_through=now, requested={4, 5})
    early = observe(day)
    assert early[1]['return_7d'] is None and 4 not in early
    rows = observe(9 * day)
    assert rows[1]['return_7d'] and not rows[1]['replay']
    assert rows[3]['prior_plays'] == 2 and rows[3]['prior_dates'] == 1
    assert rows[3]['replay'] and not rows[3]['requested_return']
    assert rows[4]['requested_return'] and not rows[5]['requested_return']
    assert rows[4]['return_7d'] is False and rows[5]['return_7d'] is None
    unknown = evidence.playback_responses(live, [], observed_through=9 * day)
    assert unknown[1]['return_7d'] is None and unknown[2]['requested_return'] is None


@pytest.mark.parametrize('generated', [False, True], ids=['album', 'generated'])
def test_real_play_to_exit_and_delayed_measurement(store, generated):
    account = store.accounts.upsert_account('listener', None, True)
    store.tracks.upsert_track('v', 'Track', 'Artist', duration_s=100)
    key = store.tracks.identity_key_for_video('v')
    queue = 'PLgenerated' if generated else 'OLAK5uy_album'
    if generated:
        store.playlists.upsert_playlist(account, queue, 'Generated', 1, 'mix', 1)
        store.playlists.mark_generated_playlist(queue)
    store.history.record_play_event(account, key, 'v', 100, playlist_ytm_id=queue,
                                    source_timezone='UTC', browser_listen_id='exact')
    identity = store.player_events.record_player_event(account, 'track_exit', 'v', 190, 200, queue, None, 200)
    rows = store.history.listening_window_plays(0, 201)
    assert len(rows) == 1 and bool(rows[0]['generated']) == generated
    assert store.history.record_browser_duration(account, 'v', 'exact', 20, audible=True)
    assert store.player_events.recent_skips_with_ts(0) == [(key, 200)]
    assert store.player_events.skip_blackouts(201) == {key: 200 + 86400}
    if not generated:
        oid = choice_evidence.issue(store, 'albums', [{'id': 'album'}], 90, context={})
        choice_evidence.respond(store, oid, 'choice', 99, option_id='album')
        choice_evidence.respond(store, oid, 'start', 100, option_id='album', details={'video_id': 'v'})
        choice_evidence.respond(store, oid, 'experience', 200, option_id='album', details={
            'player_event_id': identity, 'video_id': 'v', 'kind': 'track_exit', 'position': 190,
            'duration': 200, 'start_at': 100})
        while playback_feedback.drain(store, limit=128):
            pass
        report = choice_evidence.compile_report(store, 201)
        assert report['intent']['rows']['albums']['skipped'] == 1
        assert report['intent']['rows']['albums']['finished'] == 0
    rec_params.set_param(store, 'choice_skip_ratio', .15)
    assert store.player_events.recent_skips_with_ts(0) == []
    assert not store.player_events.skip_blackouts(201)
    assert store.history.record_browser_duration(account, 'v', 'exact', 90, audible=True)
    rows = store.history.listening_window_plays(0, 202)
    if generated:
        assert evidence.verified_completions(store, rows, 202, set()) == {str(rows[0]['id']): 200}
        assert len(evidence.eligible_plays(store, 0, 202)) == 1
        rec_params.set_param(store, 'choice_completion_ratio', .95)
        assert not evidence.verified_completions(store, rows, 202, set())
        assert not evidence.eligible_plays(store, 0, 203)
    else:
        report = choice_evidence.compile_report(store, 202)
        assert report['intent']['rows']['albums']['finished'] == 1
        assert report['intent']['rows']['albums']['skipped'] == 0
