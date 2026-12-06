"""Frontend priority saves and durable background rating delivery."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


def test_rating_reader_can_overlap_acknowledgement(file_backed_store):
    from yt_playlist.core import fao
    from yt_playlist.core.playback_inbox import inbox

    queue = inbox(file_backed_store)
    first = queue.capture('recording_rating', None, {'data': {'recording_id': 1,
        'status': 'LIKE', 'videos': []}}, 1.)
    second = queue.capture('recording_rating', None, {'data': {'recording_id': 2,
        'status': 'LIKE', 'videos': []}}, 2.)
    path = next(queue.file.records.glob(f'*-{first}.json'))
    with path.open('rb') as stream:
        unlock = fao._try_file_lock(stream, exclusive=True)
        assert unlock is not None
        try:
            assert [row['capture_id'] for row in queue.file.rows()] == [second]
        finally:
            unlock()
    assert [row['capture_id'] for row in queue.file.rows()] == [first, second]


def eventually(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        threading.Event().wait(.01)
    assert predicate()


def test_saved_rating_reads_and_pending_count_do_not_decode_captures(store, monkeypatch):
    from yt_playlist.library.ratings import main_rating

    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Artist')
    recording = store.tracks.recording_for_source('song')
    queue = store.choice_capture
    queue.capture('recording_rating', account, {'data': {
        'recording_id': recording, 'status': 'LIKE', 'videos': ['song']}}, 100.)
    for at in range(200):
        queue.capture('duration', None, {'data': {'video': 'song', 'duration': 180}}, float(at))

    def unexpected_read(*args, **kwargs):
        raise AssertionError('A saved rating or pending count must not decode queued captures')

    monkeypatch.setattr(queue.file, 'rows', unexpected_read)
    assert queue.pending() == 201
    assert store.tracks.recording_rating_status(recording) == 'INDIFFERENT'
    assert main_rating(store, 'song')['status'] == 'INDIFFERENT'


def test_unknown_video_without_an_account_cannot_claim_a_saved_rating(file_backed_store):
    store = file_backed_store
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/track/like', data={'video_id': 'unknown', 'on': '1'}).json() == {'ok': False}
        assert client.post('/now-playing/rate', json={
            'videoId': 'unknown', 'action': 'like', 'likeStatus': 'LIKE'}).json() == {'ok': False}
        assert store.playback_feedback.pending() == 0


def test_http_capture_and_sql_finish_during_worker_read(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Artist', duration_s=180)
    recording = store.tracks.recording_for_source('song')
    remote = FakeClient()
    app = create_app(store, lambda: {account: remote}, background_work=False)
    entered, release = threading.Event(), threading.Event()

    def calculate():
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        entered.set()
        assert release.wait(10)

    with TestClient(app, base_url='http://localhost') as client:
        calculation = app.state.ctx.work.start_worker(calculate)
        try:
            assert entered.wait(5)
            response = client.post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'})
            assert response.json() == {'ok': True, 'recording_id': recording, 'status': 'LIKE'}
            assert client.get(f'/track/recording/{recording}/rating').json()['status'] == 'LIKE'
            assert store.tracks.item_rating(account, 'song')['status'] == 'LIKE'
            assert not calculation.done()
            assert store.tracks.recording_rating_status(recording) == 'LIKE'
            eventually(lambda: remote.rated == [('song', 'LIKE')])
            assert not calculation.done()
        finally:
            release.set()
        calculation.result(5)


@pytest.mark.parametrize('entry', ['recording', 'now-playing', 'track-heart'])
def test_rating_save_and_followup_pass_an_unavailable_observation(file_backed_store, monkeypatch, entry):
    from yt_playlist.library import observation_projection, rating_actions

    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Artist')
    recording = store.tracks.recording_for_source('song')
    queue = store.choice_capture
    missing = queue.capture('choice_response', None, {'data': {
        'opportunity_id': 'missing-opportunity', 'kind': 'visible'}}, 1.)
    attempted, attributed = threading.Event(), threading.Event()
    apply = observation_projection.apply
    attribute = rating_actions.attribute
    rows = queue.file.rows
    app = create_app(store, dict, now_fn=lambda: 100., background_work=False)

    def unavailable(subject, row):
        if row['capture_id'] == missing:
            attempted.set()
            raise RuntimeError('Controlled earlier observation cannot finish')
        return apply(subject, row)

    def learning(subject, row):
        assert subject.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        result = attribute(subject, row)
        attributed.set()
        return result

    def background_rows(*args, **kwargs):
        assert not app.state.ctx.work.coordinator.writing, 'A frontend save must not scan saved events'
        yield from rows(*args, **kwargs)

    monkeypatch.setattr(observation_projection, 'apply', unavailable)
    monkeypatch.setattr(rating_actions, 'attribute', learning)
    monkeypatch.setattr(queue.file, 'rows', background_rows)
    with TestClient(app, base_url='http://localhost') as client:
        assert attempted.wait(5)
        if entry == 'recording':
            response = client.post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'})
        elif entry == 'track-heart':
            response = client.post('/track/like', data={'video_id': 'song', 'on': '1'})
        else:
            response = client.post('/now-playing/rate', json={
                'action': 'like', 'videoId': 'song', 'likeStatus': 'LIKE'})
        assert response.json() == {'ok': True, 'recording_id': recording, 'status': 'LIKE'}
        assert store.tracks.repository.recording_rating_status(recording) == 'LIKE'
        assert attributed.wait(5)
        eventually(lambda: all(row.get('projected') for row in rows(kind='recording_rating')))
        assert [row['capture_id'] for row in rows(kind='choice_response')] == [missing]
        assert len(list(rows(kind='recording_rating'))) == 1

    reopened = Store.open_current(store._db_path)
    remote = FakeClient()
    try:
        app = create_app(reopened, lambda: {account: remote}, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            eventually(lambda: remote.rated == [('song', 'LIKE')])
            eventually(lambda: list(reopened.choice_capture.file.rows(kind='recording_rating')) == [])
            assert [row['capture_id'] for row in reopened.choice_capture.file.rows()] == [missing]
            assert reopened.tracks.repository.recording_rating_status(recording) == 'LIKE'
    finally:
        reopened.conn.close()


def test_response_waits_for_saved_rating_while_writer_is_busy(file_backed_store, monkeypatch):
    store = file_backed_store
    store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Artist')
    recording = store.tracks.recording_for_source('song')
    app = create_app(store, dict, background_work=False)
    entered, release = threading.Event(), threading.Event()
    submitted = threading.Event()
    submit = app.state.ctx.work.submit

    def queued(*args, **kwargs):
        future = submit(*args, **kwargs)
        submitted.set()
        return future

    def write():
        entered.set()
        assert release.wait(10)

    with TestClient(app, base_url='http://localhost') as client, ThreadPoolExecutor() as requests:
        current = app.state.ctx.work.submit(write)
        try:
            assert entered.wait(5)
            monkeypatch.setattr(app.state.ctx.work, 'submit', queued)
            response = requests.submit(client.post, f'/track/recording/{recording}/rating', data={'status': 'LIKE'})
            assert submitted.wait(5)
            assert list(store.choice_capture.file.rows(kind='recording_rating')) == []
            assert not response.done()
            assert client.get(f'/track/recording/{recording}/rating').json()['status'] == 'INDIFFERENT'
            assert store.tracks.repository.recording_rating_status(recording) == 'INDIFFERENT'
        finally:
            release.set()
        current.result(5)
        assert response.result(5).json() == {'ok': True, 'recording_id': recording, 'status': 'LIKE'}
        assert store.tracks.repository.recording_rating_status(recording) == 'LIKE'


def test_slow_provider_cannot_block_newer_local_choice(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Artist')
    recording = store.tracks.recording_for_source('song')
    entered, release = threading.Event(), threading.Event()

    class Provider(FakeClient):
        def rate_song(self, video, status):
            assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
            if status == 'LIKE':
                entered.set()
                assert release.wait(10)
            return super().rate_song(video, status)

    remote = Provider()
    app = create_app(store, lambda: {account: remote}, now_fn=lambda: 100, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        url = f'/track/recording/{recording}/rating'
        try:
            assert client.post(url, data={'status': 'LIKE'}).json()['ok']
            assert entered.wait(5)
            assert client.post(url, data={'status': 'INDIFFERENT'}).json()['ok']
            eventually(lambda: (store.tracks.item_rating(account, 'song') or {}).get('status') == 'INDIFFERENT')
            assert client.get(url).json()['status'] == 'INDIFFERENT'
        finally:
            release.set()
        eventually(lambda: remote.rated == [('song', 'LIKE'), ('song', 'INDIFFERENT')])
        assert store.tracks.repository.recording_rating_status(recording) == 'INDIFFERENT'


def test_unavailable_prefix_does_not_starve_later_account_and_replays_after_restart(file_backed_store):
    store = file_backed_store
    first = store.accounts.upsert_account('Main', None, True)
    second = store.accounts.upsert_account('Other', 'other', False)
    recordings = []
    for index in range(10):
        video = f'song-{index}'
        store.tracks.upsert_track(video, f'Song {index}', 'Artist')
        recordings.append(store.tracks.recording_for_source(video))
    remote = FakeClient()
    app = create_app(store, lambda: {second: remote}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        for recording in recordings[:9]:
            assert client.post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'}).json()['ok']
        app.state.ctx.work.command(store.accounts.upsert_account, 'Main', None, False)
        app.state.ctx.work.command(store.accounts.upsert_account, 'Other', 'other', True)
        assert client.post(f'/track/recording/{recordings[-1]}/rating', data={'status': 'DISLIKE'}).json()['ok']
        eventually(lambda: ('song-9', 'DISLIKE') in remote.rated, timeout=8)
        assert all(store.tracks.item_rating(first, f'song-{index}')['status'] == 'LIKE' for index in range(9))
        eventually(lambda: len(list(store.choice_capture.file.rows(kind='recording_rating'))) == 9)
    reopened = Store.open_current(store._db_path)
    restored = FakeClient()
    try:
        app = create_app(reopened, lambda: {first: restored, second: remote}, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            eventually(lambda: len(restored.rated) == 9)
            assert set(restored.rated) == {(f'song-{index}', 'LIKE') for index in range(9)}
            eventually(lambda: reopened.playback_feedback.pending() == 0)
            assert remote.rated == [('song-9', 'DISLIKE')]
    finally:
        reopened.conn.close()
