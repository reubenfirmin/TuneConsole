"""Local page hearts use the saved recording rating in the detail query."""
from threading import Event

import pytest
from fastapi.testclient import TestClient

from tests.test_rating_capture import eventually
from tests.web.test_recording_ratings import identified_local, associate
from yt_playlist.library import ratings
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.web.app import create_app


@pytest.mark.parametrize(('initial', 'desired', 'other_status', 'expected'), [
    ('DISLIKE', 'LIKE', None, 'LIKE'),
    ('LIKE', 'INDIFFERENT', None, 'INDIFFERENT'),
    ('LIKE', 'DISLIKE', None, 'DISLIKE'),
    ('DISLIKE', 'LIKE', 'DISLIKE', 'DISLIKE'),
    ('DISLIKE', 'INDIFFERENT', 'LIKE', 'LIKE'),
    ('LIKE', 'INDIFFERENT', 'DISLIKE', 'DISLIKE'),
])
def test_local_page_reads_saved_hearts_with_details(
        file_backed_store, tmp_path, monkeypatch, initial, desired, other_status, expected):
    store = file_backed_store
    main = store.accounts.upsert_account('Main', None, True)
    recording = identified_local(store, tmp_path)
    associate(store, 'same-song', recording)
    ratings.record_observations(store, main, {'same-song': initial}, source='sync', now=10)
    # The same account's fallback playlist must yield to its saved click.
    entry = store.tracks.track_detail('same-song')['id']
    liked_music = store.playlists.upsert_playlist(main, 'LM', 'Liked Music', 1, '', 10)
    store.playlists.set_playlist_tracks(liked_music, [entry])
    if other_status:
        other = store.accounts.upsert_account('Other', 'other', False)
        ratings.record_observations(store, other, {'same-song': other_status}, source='sync', now=10)
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    app = create_app(store, dict, now_fn=lambda: 100, background_work=False)
    entered, release = Event(), Event()

    def hold_worker_read():
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        entered.set()
        assert release.wait(10)

    def unexpected_rating_lookup(*_):
        pytest.fail('Rendering Local must use the rating returned by the detail query')

    monkeypatch.setitem(app.state.ctx.templates.env.globals,
                        'recording_rating_status', unexpected_rating_lookup)
    with TestClient(app, base_url='http://localhost') as client:
        current = app.state.ctx.work.start_worker(hold_worker_read)
        try:
            assert entered.wait(5)
            url = f'/track/recording/{recording}/rating'
            assert client.post(url, data={'status': 'DISLIKE'}).json()['ok']
            result = client.post(url, data={'status': desired}).json()
            assert result == {'ok': True, 'recording_id': recording, 'status': expected}
            assert store.tracks.repository.recording_rating_status(recording) == expected
            for route in ('/library/local', '/library/local/tracks'):
                response = client.get(route)
                assert response.status_code == 200
                row, = response.context['rows']
                assert row['recording_id'] == recording
                assert row['rating_status'] == expected
                assert row['liked'] is (expected == 'LIKE')
                assert f'aria-pressed="{str(expected == "LIKE").lower()}"' in response.text
            assert not current.done()
        finally:
            release.set()
        current.result(5)
        eventually(lambda: store.tracks.repository.recording_rating_status(recording) == expected)


def test_local_page_uses_saved_device_heart_without_an_account(file_backed_store, tmp_path, monkeypatch):
    store = file_backed_store
    recording = identified_local(store, tmp_path)
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    app = create_app(store, dict, background_work=False)
    entered, release = Event(), Event()

    def hold_worker_read():
        entered.set()
        assert release.wait(10)

    with TestClient(app, base_url='http://localhost') as client:
        current = app.state.ctx.work.start_worker(hold_worker_read)
        try:
            assert entered.wait(5)
            reference = app.state.local_music.catalog['tracks']['local-song']['recordingReference']
            assert app.state.local_music.rate('local-song', reference, 'LIKE', 100)
            eventually(lambda: store.tracks.repository.recording_rating_status(recording) == 'LIKE')
            response = client.get('/library/local')
            assert response.status_code == 200
            row, = response.context['rows']
            assert row['recording_id'] == recording and row['liked'] is True
            assert row['rating_status'] == 'LIKE'
            # A recording action takes precedence over the earlier device-only action.
            assert client.post(f'/track/recording/{recording}/rating',
                               data={'status': 'INDIFFERENT'}).json()['ok']
            row, = client.get('/library/local').context['rows']
            assert row['liked'] is False and row['rating_status'] == 'INDIFFERENT'
        finally:
            release.set()
        current.result(5)


def test_local_tracks_uses_snapshot_recording_id_when_read_view_is_stale(file_backed_store, tmp_path, monkeypatch):
    store = file_backed_store
    recording = identified_local(store, tmp_path)
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    app = create_app(store, dict, background_work=False)
    orig = store.charts.registered_album_tracks
    stale_id = recording + 999

    def stale_details(local_ids):
        return [{**row, 'recording_id': stale_id, 'title': 'Stale Title'} for row in orig(local_ids)]

    monkeypatch.setattr(store.charts, 'registered_album_tracks', stale_details)
    with TestClient(app, base_url='http://localhost') as client:
        response = client.get('/library/local/tracks')
        assert response.status_code == 200
        row, = response.context['rows']
        assert row['identified'] is True
        assert row['local_metadata'] is False
        assert row['recording_id'] == recording
        meta = client.get('/songs/metadata', params={'recording_id': row['recording_id']}).json()
        assert meta['metadata']['track_id'] is not None
