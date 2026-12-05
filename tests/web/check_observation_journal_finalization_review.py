"""Normal HTTP capture survives interrupted local projection and app reopen."""
from threading import Event

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.test_rating_capture import eventually
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('interruption', ['sql-projection', 'queue-acknowledgement'])
def test_http_like_recovers_automatically_after_reopen(file_backed_store, monkeypatch, interruption):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'other', False)
    source = store.tracks.upsert_track('known', 'Song', 'Artist', None, 180)
    recording = store.tracks.recording_for_source('known')
    liked = store.playlists.upsert_playlist(account, 'LM', 'Liked Music', 0, '', 1)
    provider, wrong_account, failed = FakeClient(), FakeClient(), Event()

    if interruption == 'sql-projection':
        original = store.tracks.repository.rate_recording

        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            failed.set()
            raise OSError('Controlled interruption inside rating transaction')

        monkeypatch.setattr(store.tracks.repository, 'rate_recording', interrupt)
    else:
        def interrupt(*args):
            failed.set()
            raise OSError('Controlled interruption after provider delivery')

        monkeypatch.setattr(store._playback_feedback, 'acknowledge', interrupt)

    app = create_app(store, lambda: {account: provider, other: wrong_account},
                     now_fn=lambda: 1000., background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        response = http.post('/track/like', data={'video_id': 'known', 'on': '1'})
        assert response.status_code == 200 and response.json() == {'ok': True}
        assert failed.wait(10)
        assert store.tracks.recording_rating_status(recording) == 'LIKE'
        rows = list(store.choice_capture.file.rows(kind='recording_rating'))
        assert len(rows) == 1 and rows[0]['account_id'] == account
        assert rows[0]['observed_at'] == 1000.
        if interruption == 'sql-projection':
            assert store.tracks.item_rating(account, 'known') is None
            assert store.playlists.get_playlist_track_ids(liked) == []
            assert provider.rated == []
        else:
            assert store.tracks.item_rating(account, 'known') == {
                'status': 'LIKE', 'source': 'action', 'observed_at': 1000.}
            assert store.playlists.get_playlist_track_ids(liked) == [source]
            assert provider.rated == [('known', 'LIKE')]

    reopened = Store.open_current(store._db_path)
    try:
        app = create_app(reopened, lambda: {account: provider, other: wrong_account},
                         now_fn=lambda: 2000., background_work=False)
        with TestClient(app, base_url='http://localhost'):
            eventually(lambda: reopened.playback_feedback.pending() == 0)
            assert reopened.tracks.item_rating(account, 'known') == {
                'status': 'LIKE', 'source': 'action', 'observed_at': 1000.}
            assert reopened.tracks.item_rating(other, 'known') is None
            assert reopened.playlists.get_playlist_track_ids(liked) == [source]
            assert reopened.tracks.repository.recording_rating_status(recording) == 'LIKE'
            # If delivery acknowledgement was lost, replay sets the same
            # provider state without toggling or repeating local evidence.
            assert provider.rated == [('known', 'LIKE')] * (2 if interruption == 'queue-acknowledgement' else 1)
            assert wrong_account.rated == []
    finally:
        reopened.conn.close()
