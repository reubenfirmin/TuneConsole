"""Frontend commands take priority while durable observation jobs run separately."""
from threading import Event
from concurrent.futures import ThreadPoolExecutor
import json

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.test_rating_capture import eventually
from yt_playlist.composition import playback_feedback
from yt_playlist.composition.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('job', ['matching', 'attribution', 'evidence', 'album', 'progress', 'album_notes'])
def test_slow_job_cannot_hold_the_frontend_fifo(file_backed_store, monkeypatch, job):
    from yt_playlist.library import observation_projection
    from yt_playlist.rec import choice_evidence

    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('older-song', 'Earlier playback', 'Artist', duration_s=180)
    store.tracks.upsert_track('rated-song', 'Chosen song', 'Artist', duration_s=180)
    recording = store.tracks.recording_for_source('rated-song')
    entered, release = Event(), Event()

    def hold():
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        entered.set()
        assert release.wait(20)

    if job == 'matching':
        original = store.tracks.associate_local_metadata

        def associate(*args, **kwargs):
            if kwargs.get('video') == 'new-live-song':
                hold()
            return original(*args, **kwargs)

        monkeypatch.setattr(store.tracks, 'associate_local_metadata', associate)
        store.playback_feedback.capture('live', account, {'videoId': 'new-live-song',
            'title': 'Earlier playback', 'artist': 'Artist', 'videoVerified': True,
            'metadataVerified': True, 'brandKnown': True}, 100.)
    elif job == 'attribution':
        original = playback_feedback._attribute

        def attribute(subject, row, result, *, rating_confirmed):
            if row['body'].get('videoId') == 'older-song':
                assert subject.player_events.event_for_capture(account, 100., row['capture_id']) is not None
                hold()
            return original(subject, row, result, rating_confirmed=rating_confirmed)

        monkeypatch.setattr(playback_feedback, '_attribute', attribute)
        store.playback_feedback.capture('player', account, {'kind': 'rate',
            'url': 'https://music.youtube.com/youtubei/v1/like/like',
            'body': json.dumps({'target': {'videoId': 'older-song'}}),
            'phase': 'settled', 'success': True, 'httpStatus': 200,
            'videoId': 'older-song'}, 100.)
    elif job == 'evidence':
        original = observation_projection.apply

        def publish(subject, row):
            if row['kind'] == 'choice_offer':
                hold()
            return original(subject, row)

        monkeypatch.setattr(observation_projection, 'apply', publish)
        opportunity = choice_evidence.issue(store, 'albums', [{'id': 'album-a'}], 100., context={})
    elif job == 'album':
        original = observation_projection._album_catalog

        def album(subject, data):
            hold()
            return original(subject, data)

        monkeypatch.setattr(observation_projection, '_album_catalog', album)
        store.playback_feedback.capture('album_catalog', None, {'data': {
            'browse': 'MPREb_older', 'album': {'title': 'Earlier album', 'tracks': []}}}, 100.)
    elif job == 'progress':
        original = store.history.publish_listen_progress

        def progress(*args, **kwargs):
            hold()
            return original(*args, **kwargs)

        monkeypatch.setattr(store.history, 'publish_listen_progress', progress)
        store.playback_feedback.capture('live', account, {'videoId': 'older-song',
            'title': 'Earlier playback', 'artist': 'Artist'}, 100.)
    else:
        original = store.album_notes.repository.outputs_for

        def notes(browses):
            if 'album-a' in browses:
                hold()
            return original(browses)

        monkeypatch.setattr(store.album_notes.repository, 'outputs_for', notes)
        store.playback_feedback.capture('album_notes', None, {'data': {
            'albums': [{'browse_id': 'album-a', 'title': 'Album', 'artist': 'Artist'}],
            'visible': True}}, 100.)

    captured, = list(store.choice_capture.file.rows())
    app = create_app(store, dict, now_fn=lambda: 200., background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        try:
            assert entered.wait(5)
            assert http.post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'}).json()['ok']
            assert http.get(f'/track/recording/{recording}/rating').json()['status'] == 'LIKE'
            eventually(lambda: store.tracks.repository.recording_rating_status(recording) == 'LIKE')
            assert not release.is_set()
            retained = next(row for row in store.choice_capture.file.rows()
                            if row['capture_id'] == captured['capture_id'])
            assert store.playback_feedback.queue.frontend_sequence >= retained['sequence']
            if job == 'attribution':
                assert store.player_events.event_for_capture(account, 100., captured['capture_id']) is not None
        finally:
            release.set()
        eventually(lambda: all(row['capture_id'] != captured['capture_id']
                               for row in store.choice_capture.file.rows()))
        if job == 'matching':
            key = store.tracks.identity_key_for_video('new-live-song')
            assert store.history.last_plays_for([key])[key] == 100.
            start, = store.player_events.player_events_since(0, 'listen_start')
            assert json.loads(start['payload']).get('rating') is None
        elif job == 'evidence':
            assert store.rec_ledger.evidence().get('opportunity', opportunity)['options'] == [{'id': 'album-a'}]
        elif job == 'progress':
            assert store.onboarding_progress.read()['facts']['first_live_at'] == 100.
        elif job == 'album_notes':
            assert store.album_notes.repository.requests()['album-a']['title'] == 'Album'


def test_busy_head_cannot_be_passed_by_a_later_frontend_update(file_backed_store):
    from yt_playlist.core import fao

    store = file_backed_store
    store.tracks.upsert_track('song', 'Song', 'Artist')
    recording = store.tracks.recording_for_source('song')
    queue = store.playback_feedback.queue
    for at, status in enumerate(('LIKE', 'INDIFFERENT'), 1):
        queue.capture('recording_rating', None, {'data': {
            'recording_id': recording, 'status': status, 'videos': []}}, float(at))
    head = next(iter(sorted(queue.file.records.glob('*.json'))))
    with head.open('rb') as stream:
        unlock = fao._try_file_lock(stream, exclusive=True)
        assert unlock is not None
        try:
            with pytest.raises(fao.FileChanged):
                playback_feedback.apply_frontend(store)
            assert all(not row.get('frontend_applied') for row in queue.file.rows())
        finally:
            unlock()
    assert playback_feedback.apply_frontend(store) == 2
    assert store.tracks.repository.recording_rating_status(recording) == 'INDIFFERENT'


def test_frontend_replay_skips_worker_payloads_and_preserves_a_concurrent_append(file_backed_store, monkeypatch):
    from yt_playlist.core import fao

    store = file_backed_store
    queue = store.playback_feedback.queue
    account = store.accounts.upsert_account('Main', None, True)
    for number in range(24):
        kind = ('album_notes', 'duration', 'player')[number % 3]
        queue.capture(kind, account, {'data': {'albums': [], 'visible': False},
                                     'kind': 'state', 'videoId': 'song'}, float(number))
    listing = queue.file.names

    def append_after_snapshot():
        names = listing()
        monkeypatch.setattr(queue.file, 'names', listing)
        queue.capture('local_rating', None, {'data': {'video_id': 'later', 'status': 'LIKE'}}, 30.)
        return names

    monkeypatch.setattr(queue.file, 'names', append_after_snapshot)
    read = fao.read

    def no_worker_payload(path, *args, **kwargs):
        assert not any(f'-{kind}-' in path.name for kind in ('album_notes', 'duration', 'player'))
        return read(path, *args, **kwargs)

    monkeypatch.setattr(fao, 'read', no_worker_payload)
    assert playback_feedback.apply_frontend(store) == 1
    assert queue.frontend_sequence == 24
    assert queue.pending() == 25
    later, = queue.file.rows(kind='local_rating')
    assert not later.get('frontend_applied')


def test_frontend_replay_bounds_already_applied_records(file_backed_store):
    queue = file_backed_store.playback_feedback.queue
    for number in range(12):
        row = queue.capture_record('local_rating', None,
            {'data': {'video_id': 'song', 'status': 'LIKE'}}, float(number))
        queue.file.mark_frontend_applied(row)
    assert playback_feedback.apply_frontend(file_backed_store, limit=3) == 3
    assert queue.frontend_sequence == 3
    assert playback_feedback.apply_frontend(file_backed_store, limit=3) == 3
    assert queue.frontend_sequence == 6


def test_slow_live_job_keeps_its_start_rating_before_a_later_click(file_backed_store, monkeypatch):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Artist', duration_s=180)
    recording = store.tracks.recording_for_source('song')
    entered, release = Event(), Event()
    prepare = playback_feedback._prepare

    def held_prepare(subject, row):
        if row['kind'] == 'live':
            entered.set()
            assert release.wait(20)
        return prepare(subject, row)

    monkeypatch.setattr(playback_feedback, '_prepare', held_prepare)
    store.playback_feedback.capture('live', account, {'videoId': 'song', 'title': 'Song',
        'artist': 'Artist', 'likeStatus': 'INDIFFERENT', 'metadataVerified': True,
        'listeningId': 'original-listen'}, 100.)
    store.playback_feedback.capture('player', account, {'kind': 'listening', 'videoId': 'song',
        'listeningId': 'original-listen', 'audibleSeconds': 3., 'audibleInterval': True}, 101.)
    app = create_app(store, dict, now_fn=lambda: 200., background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        try:
            assert entered.wait(5)
            assert http.post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'}).json()['ok']
            eventually(lambda: store.tracks.repository.recording_rating_status(recording) == 'LIKE')
        finally:
            release.set()
        eventually(lambda: bool(store.player_events.player_events_since(0, 'listen_start')))
        start, = store.player_events.player_events_since(0, 'listen_start')
        assert start['at'] == 100.
        assert json.loads(start['payload'])['rating'] == 'INDIFFERENT'
        assert store.tracks.repository.recording_rating_status(recording) == 'LIKE'
        eventually(lambda: store.conn.execute(
            'SELECT audible_s FROM play_events WHERE video_id=?', ('song',)).fetchone()[0] == 3.)


def test_acquisition_runs_after_fifo_rating_updates_and_cannot_restore_a_cleared_like(file_backed_store, monkeypatch):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    entered, release = Event(), Event()
    upsert = store.tracks.upsert_track

    def held_upsert(*args, **kwargs):
        entered.set()
        assert release.wait(20)
        return upsert(*args, **kwargs)

    monkeypatch.setattr(store.tracks, 'upsert_track', held_upsert)
    store.playback_feedback.capture('rating', account, {'video_id': 'discovered', 'status': 'LIKE',
        'acquisition': {'title': 'Discovery song', 'artist': 'Artist',
                        'identity_key': 'discovery song|artist'}}, 100.)
    app = create_app(store, dict, now_fn=lambda: 200., background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        try:
            assert entered.wait(5)
            assert store.tracks.item_rating(account, 'discovered')['status'] == 'LIKE'
            assert http.post('/now-playing/rate', json={'action': 'like', 'videoId': 'discovered',
                'likeStatus': 'INDIFFERENT'}).json()['ok']
            eventually(lambda: store.tracks.item_rating(account, 'discovered')['status'] == 'INDIFFERENT')
        finally:
            release.set()
        eventually(lambda: store.tracks.recording_for_source('discovered') is not None)
        recording = store.tracks.recording_for_source('discovered')
        assert store.tracks.item_rating(account, 'discovered')['status'] == 'INDIFFERENT'
        assert store.tracks.repository.recording_rating_status(recording) == 'INDIFFERENT'


def test_frontend_writes_keep_arrival_order_while_writer_is_occupied(file_backed_store, monkeypatch):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Artist', duration_s=180)
    recording = store.tracks.recording_for_source('song')
    entered, release, writes = Event(), Event(), []
    receipts = store.playback_feedback.repository
    receipt = receipts.record_receipt
    rate = store.tracks.repository.rate_recording

    def record(row, result):
        writes.append(row['kind'])
        return receipt(row, result)

    def rating(recording, status, now):
        writes.append(status)
        return rate(recording, status, now)

    monkeypatch.setattr(receipts, 'record_receipt', record)
    monkeypatch.setattr(store.tracks.repository, 'rate_recording', rating)
    app = create_app(store, dict, now_fn=lambda: 200., background_work=False)

    def write():
        entered.set()
        assert release.wait(20)

    with TestClient(app, base_url='http://localhost') as http, ThreadPoolExecutor() as requests:
        writer = app.state.ctx.work.submit(write)
        submitted = []
        submit = app.state.ctx.work.submit

        def queued(*args, **kwargs):
            future = submit(*args, **kwargs)
            submitted.append(future)
            return future

        try:
            assert entered.wait(5)
            monkeypatch.setattr(app.state.ctx.work, 'submit', queued)
            store.playback_feedback.capture('player', account, {'kind': 'rate',
                'url': 'https://music.youtube.com/youtubei/v1/like/like',
                'body': json.dumps({'target': {'videoId': 'older-song'}}),
                'phase': 'settled', 'success': True, 'httpStatus': 200}, 100.)
            url = f'/track/recording/{recording}/rating'
            responses = []
            for count, status in enumerate(('LIKE', 'INDIFFERENT'), 1):
                responses.append(requests.submit(http.post, url, data={'status': status}))
                eventually(lambda: len(submitted) == count)
                assert not responses[-1].done()
            assert [row['kind'] for row in store.choice_capture.file.rows()] == ['player']
            assert writes == []
            assert store.tracks.repository.recording_rating_status(recording) == 'INDIFFERENT'
        finally:
            release.set()
        writer.result(5)
        assert [response.result(5).json()['status'] for response in responses] == ['LIKE', 'INDIFFERENT']
        eventually(lambda: len(writes) == 3 and
                   store.tracks.repository.recording_rating_status(recording) == 'INDIFFERENT')
        assert writes == ['LIKE', 'INDIFFERENT', 'player']
        assert store.tracks.repository.recording_rating_status(recording) == 'INDIFFERENT'
        rows = store.player_events.player_events_since(0, 'confirmed_rating')
        assert len([row for row in rows if row['video_id'] == 'song']) == 2


def test_restart_after_local_commit_keeps_background_jobs_and_original_action_evidence(file_backed_store, monkeypatch):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Artist')
    recording = store.tracks.recording_for_source('song')
    app = create_app(store, dict, now_fn=lambda: 100., background_work=False)
    monkeypatch.setattr(app.state.ctx, '_apply_observations', lambda: None)
    monkeypatch.setattr(app.state.ctx, '_deliver_ratings', lambda: None)
    with TestClient(app, base_url='http://localhost') as http:
        for status in ('LIKE', 'INDIFFERENT'):
            result = http.post(f'/track/recording/{recording}/rating', data={'status': status}).json()
            assert result == {'ok': True, 'recording_id': recording, 'status': status}
        assert store.tracks.repository.recording_rating_status(recording) == 'INDIFFERENT'
        captured = list(store.choice_capture.file.rows(kind='recording_rating'))
        assert [row['body']['data']['status'] for row in captured] == ['LIKE', 'INDIFFERENT']
        assert all(row.get('frontend_applied') for row in captured)
        assert captured[1]['observed_at'] > captured[0]['observed_at']

    reopened = Store.open_current(store._db_path)
    provider = FakeClient()
    try:
        app = create_app(reopened, lambda: {account: provider}, now_fn=lambda: 200., background_work=False)
        with TestClient(app, base_url='http://localhost'):
            eventually(lambda: reopened.playback_feedback.pending() == 0)
            assert reopened.tracks.repository.recording_rating_status(recording) == 'INDIFFERENT'
            rows = reopened.player_events.player_events_since(0, 'confirmed_rating')
            assert len(rows) == 2
            assert [row['at'] for row in rows] == [row['observed_at'] for row in captured]
            assert provider.rated == [('song', 'INDIFFERENT')]
    finally:
        reopened.conn.close()


def test_interrupted_rating_handoff_reconciles_saved_sql_and_replays_after_restart(file_backed_store, monkeypatch):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Artist')
    recording = store.tracks.recording_for_source('song')
    mark = store.choice_capture.file.mark_frontend_applied

    def interrupted(row):
        raise OSError('Controlled interruption after local SQL commit')

    monkeypatch.setattr(store.choice_capture.file, 'mark_frontend_applied', interrupted)
    app = create_app(store, dict, now_fn=lambda: 100., background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        result = http.post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'}).json()
        assert result == {'ok': False}
        assert http.get(f'/track/recording/{recording}/rating').json()['status'] == 'LIKE'
        captured, = store.choice_capture.file.rows(kind='recording_rating')
        assert not captured.get('frontend_applied')
    monkeypatch.setattr(store.choice_capture.file, 'mark_frontend_applied', mark)

    reopened = Store.open_current(store._db_path)
    remote = FakeClient()
    try:
        app = create_app(reopened, lambda: {account: remote}, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            eventually(lambda: remote.rated == [('song', 'LIKE')])
            eventually(lambda: reopened.playback_feedback.pending() == 0)
            assert reopened.tracks.repository.recording_rating_status(recording) == 'LIKE'
            events = reopened.player_events.player_events_since(0, 'confirmed_rating')
            assert len(events) == 1 and events[0]['at'] == captured['observed_at']
    finally:
        reopened.conn.close()


def test_observation_turn_reads_the_queue_folder_once(file_backed_store, monkeypatch):
    import os
    from pathlib import Path

    store = file_backed_store
    queue = store.playback_feedback.queue
    account = store.accounts.upsert_account('Main', None, True)
    for number in range(12):
        queue.capture('album_notes', account, {'data': {'albums': [], 'visible': False}}, float(number))
    listings = []

    def counted(target):
        def run(path, *args, **kwargs):
            if Path(path) == queue.file.records:
                listings.append(target.__name__)
            return target(path, *args, **kwargs)
        return run

    monkeypatch.setattr(os, 'listdir', counted(os.listdir))
    monkeypatch.setattr(os, 'scandir', counted(os.scandir))
    monkeypatch.setattr(Path, 'glob', counted(Path.glob))

    assert playback_feedback.drain(store) == 8
    assert len(listings) == 1, listings
    monkeypatch.undo()
    assert [row['observed_at'] for row in queue.file.rows()] == [8.0, 9.0, 10.0, 11.0]


def test_choice_inbox_queries_skip_non_choice_payloads(file_backed_store, monkeypatch):
    from types import SimpleNamespace
    from yt_playlist.rec.worker_tasks import ServingTasks
    from yt_playlist.core import fao

    store = file_backed_store
    queue = store.playback_feedback.queue
    account = store.accounts.upsert_account('Main', None, True)
    for index, kind in enumerate(('player', 'duration', 'live', 'action', 'served', 'album_notes')):
        queue.capture(kind, account, {'videoId': 'song', 'data': {'albums': [], 'visible': False}}, float(index))

    reads = []
    original_read = fao.read

    def observed_read(path, *args, **kwargs):
        if path.parent == queue.file.records:
            reads.append(path.name)
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(fao, 'read', observed_read)
    commands = ServingTasks(SimpleNamespace(store=store), None)

    assert store.choice_capture.opportunities() == set()
    assert not store.choice_capture.has_choice_captures()
    assert not commands.observations_pending()
    assert not store.choice_capture.file.has_kinds(('recording_rating',))
    assert reads == []

    queue.capture('choice_offer', None, {'data': {
        'record': {'id': 'offer-1'}, 'context': {}}}, 20.)
    queue.capture('choice_response', None, {'data': {
        'opportunity_id': 'offer-2'}}, 21.)
    queue.capture('recording_rating', account, {'data': {
        'recording_id': 1, 'status': 'LIKE', 'videos': ['song']}}, 22.)

    assert store.choice_capture.has_choice_captures()
    assert commands.observations_pending()
    assert store.choice_capture.file.has_kinds(('recording_rating',))
    assert reads == []

    assert store.choice_capture.opportunities() == {'offer-1', 'offer-2'}
    assert len(reads) == 2
    assert all('-choice_offer-' in name or '-choice_response-' in name for name in reads)


def test_older_local_rating_replay_cannot_overwrite_newer_recording_rating(file_backed_store, tmp_path):
    from tests.web.test_recording_ratings import identified_local
    from yt_playlist.library import rating_actions

    store = file_backed_store
    recording = identified_local(store, tmp_path)
    assert rating_actions.save(store, recording, 'LIKE', 100.0)['status'] == 'LIKE'
    store.choice_capture.record('local_rating', {
        'media_id': 'local-song', 'reference': '11111111-1111-4111-8111-111111111111',
        'recording_id': recording, 'status': 'DISLIKE', 'emit': False,
    }, 30.0)
    assert playback_feedback.apply_frontend(store) >= 1
    assert store.tracks.repository.recording_rating_status(recording) == 'LIKE'
    assert store.tracks.repository.device_rating('local-song') == 'LIKE'


def test_coordinator_delivers_search_rating_attribution_after_mid_write_skip(file_backed_store, monkeypatch):
    import time
    from yt_playlist.rec import choice_evidence, search_choices

    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('owned-song', 'Owned Song', 'Artist', duration_s=180)
    store.tracks.upsert_track('confirmed-copy', 'Owned Song', 'Artist', duration_s=180)
    original = store.tracks.recording_for_source('owned-song')
    copy = store.tracks.recording_for_source('confirmed-copy')
    offer = search_choices.choose(store, original, 'search-first', 90)
    search_choices.choose(store, copy, 'search-second', 91)
    store.tracks.associate_youtube_item('owned-song', copy, source='test-confirmed-match',
                                        evidence={'same_recording': True}, now=95, same_recording=True)
    assert not hasattr(store.choice_capture, 'wake')

    mark = store.choice_capture.file.mark_frontend_applied
    mid_write_entered, release_mid_write = Event(), Event()

    def held_mark(row):
        mid_write_entered.set()
        assert release_mid_write.wait(5)
        return mark(row)

    monkeypatch.setattr(store.choice_capture.file, 'mark_frontend_applied', held_mark)
    remote = FakeClient()
    app = create_app(store, lambda: {account: remote}, now_fn=lambda: 100., background_work=False)
    with TestClient(app, base_url='http://localhost') as http, ThreadPoolExecutor(max_workers=1) as pool:
        pending_post = pool.submit(
            http.post, f'/track/recording/{copy}/rating',
            data={'status': 'LIKE', 'listening_choice': offer})
        try:
            assert mid_write_entered.wait(5)
            # Let an ordinary rating-delivery tick inspect the unapplied capture
            # while save() is still finishing; it must not enter a 5s error sleep.
            assert app.state.ctx._deliver_ratings() is None
        finally:
            release_mid_write.set()
        assert pending_post.result(5).json()['status'] == 'LIKE'
        started = time.monotonic()
        expected = dict(days=1, sessions=2, songs_played=0, finished=0, skipped=0, liked=1)
        eventually(lambda: choice_evidence.compile_report(store, 101)['intent']['rows']['search'] == expected,
                   timeout=3.0)
        assert time.monotonic() - started < 3.0
        eventually(lambda: remote.rated == [('owned-song', 'LIKE')], timeout=3.0)


def test_search_rating_attribution_proceeds_during_provider_failure_cooldown(file_backed_store):
    import time
    from yt_playlist.rec import choice_evidence, search_choices

    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('flaky-song', 'Flaky Song', 'Artist', duration_s=180)
    store.tracks.upsert_track('searched-song', 'Searched Song', 'Artist', duration_s=180)
    flaky_recording = store.tracks.recording_for_source('flaky-song')
    searched_recording = store.tracks.recording_for_source('searched-song')
    offer = search_choices.choose(store, searched_recording, 'search-cooldown', 90)

    attempts = []

    class FlakyProvider(FakeClient):
        def rate_song(self, video, status):
            attempts.append((video, status, time.monotonic()))
            if video == 'flaky-song':
                raise RuntimeError('Temporary YouTube failure')
            return super().rate_song(video, status)

    remote = FlakyProvider()
    app = create_app(store, lambda: {account: remote}, now_fn=lambda: 100., background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        assert http.post(f'/track/recording/{flaky_recording}/rating', data={'status': 'LIKE'}).json()['ok']
        eventually(lambda: len(attempts) == 1, timeout=3.0)

        started = time.monotonic()
        assert http.post(f'/track/recording/{searched_recording}/rating',
                         data={'status': 'LIKE', 'listening_choice': offer}).json()['ok']
        expected = dict(days=1, sessions=1, songs_played=0, finished=0, skipped=0, liked=1)
        eventually(lambda: choice_evidence.compile_report(store, 101)['intent']['rows']['search'] == expected,
                   timeout=2.5)
        assert time.monotonic() - started < 2.5
        eventually(lambda: remote.rated == [('searched-song', 'LIKE')], timeout=2.5)
        # The failing item remained in its 5s cooldown instead of spamming retries every 0.5s.
        assert [video for video, _, _ in attempts if video == 'flaky-song'] == ['flaky-song']


def test_capture_hook_wakes_journals_without_wake_attribute_and_skips_empty_observation_run(
        file_backed_store, monkeypatch):
    from yt_playlist.composition import playback_feedback

    store = file_backed_store
    app = create_app(store, lambda: {}, now_fn=lambda: 100., background_work=False)
    woken = []
    monkeypatch.setattr(app.state.ctx.work.coordinator, 'wake', lambda key: woken.append(key) or True)

    assert not hasattr(store.choice_capture, 'wake')
    store.choice_capture.capture_record('recording_rating', 1, {'data': {'status': 'LIKE'}}, 100.0)
    assert woken == []

    store.choice_capture.capture_record('rating', 1, {'video_id': 'v1', 'status': 'LIKE'}, 101.0)
    assert woken == ['frontend journal', 'observation journal']

    store.choice_capture.capture_record('player', 1, {'videoId': 'v1', 'kind': 'ended'}, 102.0)
    assert woken[-1] == 'observation journal'

    # Empty observation queue returns None without invoking playback_feedback drain.
    store.choice_capture.file.records.mkdir(parents=True, exist_ok=True)
    for path in store.choice_capture.file.records.glob('*.json'):
        path.unlink()
    drain_calls = []
    monkeypatch.setattr(playback_feedback, 'drain', lambda *a, **kw: drain_calls.append(True))
    assert app.state.ctx._apply_observations() is None
    assert drain_calls == []
