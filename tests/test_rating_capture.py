"""Frontend capture, single-writer publication and durable rating delivery."""
import threading
import time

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
            assert response.json() == {'ok': True}
            assert client.get(f'/track/recording/{recording}/rating').json()['status'] == 'LIKE'
            eventually(lambda: (store.tracks.item_rating(account, 'song') or {}).get('status') == 'LIKE')
            assert not calculation.done()
            assert remote.rated == []
            assert store.tracks.recording_rating_status(recording) == 'LIKE'
        finally:
            release.set()
        calculation.result(5)
        eventually(lambda: remote.rated == [('song', 'LIKE')])


def test_capture_exposes_backend_intent_while_writer_is_busy(file_backed_store):
    store = file_backed_store
    store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Artist')
    recording = store.tracks.recording_for_source('song')
    app = create_app(store, dict, background_work=False)
    entered, release = threading.Event(), threading.Event()

    def write():
        entered.set()
        assert release.wait(10)

    with TestClient(app, base_url='http://localhost') as client:
        current = app.state.ctx.work.submit(write)
        try:
            assert entered.wait(5)
            assert client.post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'}).json() == {'ok': True}
            assert client.get(f'/track/recording/{recording}/rating').json()['status'] == 'LIKE'
            assert len(list(store.choice_capture.file.rows(kind='recording_rating'))) == 1
            assert store.tracks.repository.recording_rating_status(recording) == 'INDIFFERENT'
        finally:
            release.set()
        current.result(5)
        eventually(lambda: store.tracks.repository.recording_rating_status(recording) == 'LIKE')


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
            assert client.post(url, data={'status': 'LIKE'}).json() == {'ok': True}
            assert entered.wait(5)
            assert client.post(url, data={'status': 'INDIFFERENT'}).json() == {'ok': True}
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
