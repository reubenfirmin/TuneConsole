"""Current learning must reach serving while the normal worker catches up."""
from contextlib import closing
import logging
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

from yt_playlist.composition.store import Store
from yt_playlist.core.rec_model_policy import CHOICE_SUPPORT_SURFACE, PERMANENT_SURFACE, PERMANENT_WORK
from yt_playlist.core.listening_calendar import day_at
from yt_playlist.rec import layers, permanent_taste
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.rec.worker_queue import Job

DAY = 86400


def track(store, video, artist):
    identity = store.tracks.upsert_track(video, video, artist)
    store.tracks.set_track_genre(identity, 'techno')
    return store.tracks.identity_key_for_video(video)


def home_pass(store, now, *, page_size=8, timing=None):
    """Real Home dispatch and taste stage; unrelated shelf producers are fixtures."""
    worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: now,
        client_provider=dict, logger=logging.getLogger(__name__)), enabled=False)
    stages = []

    def stage(name, target, *args, **kwargs):
        stages.append(name)
        if target is permanent_taste.prepare:
            return worker._stage(name, target, *args, page_size=page_size, **kwargs)
        if name == 'Album choices':
            return {'items': []}
        return False

    worker.tasks.stage = stage
    # Dispatch retains the ordinary retry state and persistent taste documents.
    worker.jobs.merge(Job.HOME)
    worker.jobs.merge(Job.TASTE)
    started = monotonic()
    history = permanent_taste._prepare_history

    def historical_page(*args, **kwargs):
        published = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
        # This read is before any historical work in this worker pass, after
        # the current publication's transaction has committed.
        assert published is not None and published['current']['through'] == now
        if timing is not None:
            timing['current_publication_s'] = monotonic() - started
        return history(*args, **kwargs)

    with patch.object(permanent_taste, '_prepare_history', historical_page):
        worker.work.command(lambda: list(worker._run_pending()))
    worker.work.coordinator.shutdown()
    assert worker.work.coordinator.join(5)
    if timing is not None:
        timing['worker_pass_s'] = monotonic() - started
    assert stages[0] == 'permanent listener evidence'
    assert worker.jobs.retry[Job.TASTE].retry_at >= worker.jobs.retry[Job.TASTE].attempted_at + 5
    return store.rec_proposals.get_proposals(PERMANENT_SURFACE)


def add_backlog(store, account, now, *, count=1000):
    key = track(store, 'priority-historical', 'Priority historical artist')
    for index in range(count):
        store.history.record_play_event(account, key, 'priority-historical',
            now - 100 * DAY + index * 180, source_timezone='UTC')


def exercise_current_priority(store, now, *, page_size=8):
    """Also used on the user's isolated library, with its real unfinished history."""
    account = store.accounts.upsert_account('priority-worker-check', None, False)
    artists = ('Priority current first', 'Priority current second')
    for index, artist in enumerate(artists):
        video = f'priority-current-{index}'
        key = track(store, video, artist)
        for days in (2, 1):
            store.history.record_play_event(account, key, video, now - days * DAY, source_timezone='UTC')

    first = home_pass(store, now - 120, page_size=page_size)
    checkpoint = store.rec_proposals.get_proposals(PERMANENT_WORK)
    assert checkpoint and checkpoint['after'][0] < now - 30 * DAY
    assert all(f'artist:{artist}' not in first['weights'] for artist in artists)

    # A confirmed current Like supplies the third independent day; the replay is
    # still processing much older events and cannot have reached this Like.
    store.tracks.record_item_ratings(account, {'priority-current-0': 'LIKE'}, source='api', now=now)
    current_timing = {}
    second = home_pass(store, now, page_size=page_size, timing=current_timing)
    progressed = store.rec_proposals.get_proposals(PERMANENT_WORK)
    assert progressed['until'] == checkpoint['until']
    assert tuple(progressed['after']) > tuple(checkpoint['after'])
    axis = f'artist:{artists[0]}'
    assert second['weights'][axis] > 1.
    assert store.rec_model.baseline_weights(now)[axis] == second['weights'][axis]
    assert second['facets'][axis]['support'] == 1.5
    evidence = second['evidence'][axis]
    assert len(evidence) == 3
    assert {row['at'] for row in evidence} == {now, now - DAY, now - 2 * DAY}
    assert len({row['episode'] for row in evidence}) == 3

    # A new process resumes the saved history cursor. Further current activity
    # still publishes first, without stacking another copy of earlier evidence.
    path = store._db_path
    store.conn.close()
    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert restarted.rec_proposals.get_proposals(PERMANENT_WORK) == progressed
        restarted.tracks.record_item_ratings(account, {'priority-current-1': 'LIKE'}, source='api', now=now + 60)
        restart_timing = {}
        third = home_pass(restarted, now + 60, page_size=page_size, timing=restart_timing)
        after_restart = restarted.rec_proposals.get_proposals(PERMANENT_WORK)
        assert after_restart['until'] == checkpoint['until']
        assert tuple(after_restart['after']) > tuple(progressed['after'])
        second_axis = f'artist:{artists[1]}'
        assert third['facets'][second_axis]['support'] == 1.5
        assert restarted.rec_model.baseline_weights(now + 60)[second_axis] > 1.
        assert third['evidence'][axis] == evidence
        graduation_count = len(restarted.rec_signals.recent_graduations(limit=None))
        fourth = home_pass(restarted, now + 60, page_size=page_size)
        assert fourth['weights'] == third['weights']
        assert fourth['evidence'][axis] == evidence
        assert len(restarted.rec_signals.recent_graduations(limit=None)) == graduation_count
        assert tuple(restarted.rec_proposals.get_proposals(PERMANENT_WORK)['after']) > tuple(after_restart['after'])
    return {'first_current_through': second['current']['through'],
            'historical_cutoff': checkpoint['until'],
            'cursor_before': checkpoint['after'], 'cursor_after': after_restart['after'],
            'current_support': second['facets'][axis]['support'], 'restart_support': third['facets'][second_axis]['support'],
            'current_timing': current_timing, 'restart_timing': restart_timing, 'page_size': page_size}


def test_current_activity_publishes_before_history_and_survives_restart(file_backed_store):
    store, now = file_backed_store, 200 * DAY + 3600
    account = store.accounts.upsert_account('historical', None, True)
    add_backlog(store, account, now)
    exercise_current_priority(store, now)


def test_current_candidates_do_not_borrow_expired_historical_support(file_backed_store):
    store, now = file_backed_store, 200 * DAY + 3600
    account = store.accounts.upsert_account('listener', None, True)
    add_backlog(store, account, now)
    key = track(store, 'expired-votes', 'Expired candidate')
    for days in (60, 59):
        store.history.record_play_event(account, key, 'expired-votes', now - days * DAY, source_timezone='UTC')
    store.tracks.record_item_ratings(account, {'expired-votes': 'LIKE'}, source='api', now=now)
    result = home_pass(store, now)
    axis = 'artist:Expired candidate'
    assert axis not in result['weights']
    assert result['facets'][axis]['days'] == 1
    assert result['facets'][axis]['support'] == 1.
    assert [event['at'] for event in result['evidence'][axis]] == [now]


def test_current_generated_completion_keeps_original_age_and_half_strength(file_backed_store):
    store, now = file_backed_store, 200 * DAY + 3600
    account = store.accounts.upsert_account('listener', None, True)
    add_backlog(store, account, now)
    key = track(store, 'priority-generated', 'Current completion')
    queue = 'PLPRIORITYGENERATED'
    store.playlists.upsert_playlist(account, queue, 'Generated', 1, 'mix', now)
    store.playlists.mark_generated_playlist(queue)
    store.tracks.record_item_ratings(account, {'priority-generated': 'LIKE'}, source='api', now=now - 3 * DAY)
    store.history.record_play_event(account, key, 'priority-generated', now - 2 * DAY, source_timezone='UTC')
    for at in (now - DAY, now - 60):
        store.history.record_play_event(account, key, 'priority-generated', at,
            playlist_ytm_id=queue, source_timezone='UTC')
    store.player_events.record_player_event(account, 'ended', 'priority-generated', 180, 180, queue, None, now - DAY + 180)
    before = home_pass(store, now)
    axis = 'artist:Current completion'
    assert before['facets'][axis]['support'] == 1.375
    assert axis not in before['weights']
    cursor = store.rec_proposals.get_proposals(PERMANENT_WORK)['after']
    store.player_events.record_player_event(account, 'ended', 'priority-generated', 180, 180, queue, None, now + 120)
    after = home_pass(store, now + 120)
    assert after['facets'][axis]['support'] == 1.5
    assert after['weights'][axis] > 1.
    completions = [event for event in after['evidence'][axis] if event['source'] == 'Completed generated play']
    assert {event['at'] for event in completions} == {now - DAY, now - 60}
    assert {event['amount'] for event in completions} == {.125}
    assert tuple(store.rec_proposals.get_proposals(PERMANENT_WORK)['after']) > tuple(cursor)


def test_choices_steering_and_feedback_publish_without_restarting_history(file_backed_store):
    store, now = file_backed_store, 200 * DAY + 3600
    account = store.accounts.upsert_account('listener', None, True)
    add_backlog(store, account, now)
    key = track(store, 'priority-choice', 'Current choice artist')
    choices = {}

    def observations(at):
        session = layers.PlaybackSession(str(account), at, at)
        store.player_events.record_steering('genre:techno', 'taste_genres', 1, at, session)
        store.player_events.record_recommendation_vote('order:adventurous', 'playlist_flow', 1, at, account, at)
        choices[day_at(at, 'UTC')] = (session.episode, 1.)
        store.rec_proposals.put_proposals(CHOICE_SUPPORT_SURFACE,
            {'version': str(at), 'tracks': {key: choices}}, at)

    observations(now - 2 * DAY)
    observations(now - DAY)
    before = home_pass(store, now - 120)
    axes = ('genre:techno', 'order:adventurous', 'artist:Current choice artist')
    assert all(axis not in before['weights'] for axis in axes)
    cursor = store.rec_proposals.get_proposals(PERMANENT_WORK)
    observations(now)
    after = home_pass(store, now)
    assert all(after['weights'][axis] > 1. for axis in axes)
    assert all(after['facets'][axis]['days'] == 3 for axis in axes)
    progressed = store.rec_proposals.get_proposals(PERMANENT_WORK)
    assert progressed['until'] == cursor['until']
    assert tuple(progressed['after']) > tuple(cursor['after'])


def test_current_updates_retain_earned_support_without_stacking_it(file_backed_store):
    from tests.rec.test_permanent_taste import _complete

    store, now = file_backed_store, 200 * DAY + 3600
    account = store.accounts.upsert_account('listener', None, True)
    key = track(store, 'earned-old', 'Earned artist')
    newer = track(store, 'earned-new', 'Earned artist')
    for days in (70, 69, 68):
        store.history.record_play_event(account, key, 'earned-old', now - days * DAY, source_timezone='UTC')
    store.tracks.record_item_ratings(account, {'earned-old': 'LIKE'}, source='api', now=now - 70 * DAY + 60)
    earned = _complete(store, now - 60 * DAY)
    axis = 'artist:Earned artist'
    assert earned['facets'][axis]['support'] == 1.5
    add_backlog(store, account, now)
    for days in (14, 13):
        store.history.record_play_event(account, newer, 'earned-new', now - days * DAY, source_timezone='UTC')
    store.tracks.record_item_ratings(account, {'earned-new': 'LIKE'}, source='api', now=now - 12 * DAY)
    current = home_pass(store, now)
    assert current['facets'][axis]['days'] == 6
    assert current['facets'][axis]['support'] == 3.
    assert current['weights'][axis] > earned['weights'][axis]
    track(store, 'unrelated-like', 'Unrelated artist')
    store.tracks.record_item_ratings(account, {'unrelated-like': 'LIKE'}, source='api', now=now + DAY)
    refreshed = home_pass(store, now + DAY)
    assert refreshed['weights'][axis] == current['weights'][axis]
    assert refreshed['evidence'][axis] == current['evidence'][axis]


def test_overlap_with_published_episode_does_not_create_another_day(file_backed_store):
    from tests.rec.test_permanent_taste import _complete

    store, midnight = file_backed_store, 200 * DAY
    account = store.accounts.upsert_account('listener', None, True)
    key = track(store, 'episode-old', 'Episode artist')
    track(store, 'episode-new-like', 'Episode artist')
    for days in (2, 1, 0):
        store.history.record_play_event(account, key, 'episode-old', midnight - days * DAY - 300,
            source_timezone='UTC')
    store.tracks.record_item_ratings(account, {'episode-old': 'LIKE'}, source='api', now=midnight - 2 * DAY - 240)
    previous = _complete(store, midnight - 60)
    axis = 'artist:Episode artist'
    assert previous['facets'][axis]['days'] == 3
    # Exercise a saved publication predating retention of the episode field.
    for events in previous['evidence'].values():
        for event in events:
            event.pop('episode', None)
    store.rec_proposals.put_proposals(PERMANENT_SURFACE, previous, midnight - 60)
    store.tracks.record_item_ratings(account, {'episode-new-like': 'LIKE'}, source='api', now=midnight + 60)
    current = home_pass(store, midnight + 60, page_size=1)
    assert current['facets'][axis]['days'] == 3
    assert current['facets'][axis]['support'] == 2.25
    assert len({event['episode'] for event in current['evidence'][axis]}) == 3
