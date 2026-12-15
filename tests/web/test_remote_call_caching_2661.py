import threading
from fastapi.testclient import TestClient

from yt_playlist.web.app import create_app


def test_artist_page_caches_profile_and_defers_alias_checks(store):
    from tests.repos.test_album_aliases import ALIAS, OLD, release

    payload = release()
    store.tracks.upsert_track('video-0', 'video-0', 'All Them Witches', payload['title'], 181,
                              album_browse_id=OLD, artist_browse_id='UC_artist')
    artist_calls = []
    alias_started = threading.Event()
    release_alias = threading.Event()

    class Client:
        def get_artist(self, bid):
            artist_calls.append(bid)
            return {'name': 'All Them Witches', 'albums': {'results': [
                {'browseId': ALIAS, 'title': payload['title'], 'year': '2015'}]}}

        def get_album(self, bid):
            alias_started.set()
            assert release_alias.wait(5)
            return payload

    app = create_app(store, lambda: {1: Client()}, background_work=False, now_fn=lambda: 1000)
    try:
        with TestClient(app, base_url='http://127.0.0.1') as client:
            first = client.get('/artist', params={'name': 'All Them Witches', 'browse': 'UC_artist'})
            assert first.status_code == 200
            # GET /artist returned without waiting for get_album alias verification.
            assert alias_started.wait(2)
            release_alias.set()
            app.state.ctx.work.wait(5)
            second = client.get('/artist', params={'name': 'All Them Witches', 'browse': 'UC_artist'})
            assert second.status_code == 200
            assert artist_calls == ['UC_artist']
    finally:
        release_alias.set()


def test_inline_album_skips_heavy_queries_and_caches_live_fetch(store, monkeypatch):
    from yt_playlist.rec import album_choices, album_notes

    album_calls = []

    class Client:
        def get_album(self, bid):
            album_calls.append(bid)
            return {
                'title': 'Live Inline Album',
                'artists': [{'name': 'Artist', 'id': 'UC_artist'}],
                'year': '2024',
                'thumbnails': [],
                'tracks': [{'title': 'Track 1', 'videoId': 'v1', 'duration': '3:00',
                            'artists': [{'name': 'Artist', 'id': 'UC_artist'}]}],
            }

    store.activity_paused = True
    app = create_app(store, lambda: {1: Client()}, background_work=False)

    def forbidden(*args, **kwargs):
        raise AssertionError('Inline album load should not run full-page queries')

    monkeypatch.setattr(album_choices, 'load', forbidden)
    monkeypatch.setattr(album_choices, 'feedback_state', forbidden)
    monkeypatch.setattr(album_notes, 'read', forbidden)
    monkeypatch.setattr(store.genres, 'all_genres', forbidden)
    monkeypatch.setattr(store.genres, 'get_genre_whitelist', forbidden)
    monkeypatch.setattr(app.state.ctx.jobs, 'find_active_album', forbidden)
    monkeypatch.setattr(store.enrichment_reports, 'conflict_count_for_entries', forbidden)

    with TestClient(app, base_url='http://127.0.0.1') as client:
        first = client.get('/album/inline', params={'browse': 'MPREb_inline_live'})
        second = client.get('/album/inline', params={'browse': 'MPREb_inline_live'})
        assert first.status_code == 200
        assert second.status_code == 200
        assert 'Track 1' in first.text
        assert album_calls == ['MPREb_inline_live']


def test_bare_track_page_caches_live_song_lookup(store):
    song_calls = []

    class Client:
        def get_song(self, video_id):
            song_calls.append(video_id)
            return {'videoDetails': {
                'title': 'Cached Bare Song',
                'author': 'Artist',
                'channelId': 'UC_artist',
                'lengthSeconds': '125',
            }}

    app = create_app(store, lambda: {1: Client()}, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        first = client.get('/track/bare-cached-1')
        second = client.get('/track/bare-cached-1')
        assert first.status_code == 200 and 'Cached Bare Song' in first.text
        assert second.status_code == 200 and 'Cached Bare Song' in second.text
        assert song_calls == ['bare-cached-1']
