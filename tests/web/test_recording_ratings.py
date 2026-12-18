"""Recording actions change retained ratings across its confirmed sources."""
from threading import Event
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.test_rating_capture import eventually
from tests.test_playlist_mirroring import _video
from yt_playlist.library import ratings
from yt_playlist.library.local_music import LocalMusic, file_revision
from yt_playlist.web.app import create_app


@pytest.fixture(autouse=True)
def _no_background_local_identification(monkeypatch):
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)


def identified_local(store, tmp_path):
    path = tmp_path / 'song.mp3'
    path.write_bytes(b'local audio fixture')
    store.tracks.publish_local_music({
        'folders': {str(tmp_path): {'available': True, 'indexed': 1}},
        'files': {'local-song': {
            'root': str(tmp_path), 'file': path.name, 'revision': file_revision(path.stat()),
            'title': 'Song', 'artist': 'Artist', 'duration': 180, 'tagged': True,
            'identification': {'verified': True,
                'recording_id': 'b6e98506-5896-47ba-8a99-af2dd8cebb18',
                'title': 'Song', 'artist': 'Artist'},
        }},
    }, 20)
    return store.tracks.recording_for_source('local-song')


def associate(store, video, recording):
    _video(store, video)
    store.tracks.associate_youtube_item(video, recording, source='review',
        evidence={'same_recording': True}, now=20, same_recording=True)


@pytest.mark.parametrize(('account_name', 'at', 'expected'), [
    ('Main', 101, 'INDIFFERENT'), ('Main', 99, 'LIKE'), ('Other', 101, 'LIKE')])
def test_native_clear_replaces_only_an_older_main_device_action(store, account_name, at, expected):
    main = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'other', False)
    store.tracks.upsert_track('same-song', 'Song', 'Artist', duration_s=180)
    recording = store.tracks.recording_for_source('same-song')
    ratings.record_observations(store, main, {'same-song': 'LIKE'}, source='action', now=100)
    with store.tracks.repository.rating_transaction():
        store.tracks.repository.rate_recording(recording, 'LIKE', 100)
    ratings.record_observations(store, main if account_name == 'Main' else other,
                               {'same-song': 'INDIFFERENT'}, source='api', now=at)
    assert store.tracks.repository.recording_device_rating(recording)['status'] == expected
    assert store.tracks.recording_rating_status(recording) == expected
    if account_name == 'Other':
        assert store.tracks.item_rating(main, 'same-song')['status'] == 'LIKE'


def test_metadata_copies_project_the_same_heart_through_all_rating_routes(store, tmp_path):
    main = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('youtube-copy', 'Song', 'Artist', duration_s=181, available=True)
    recording = identified_local(store, tmp_path)
    assert store.tracks.recording_for_source('youtube-copy') == recording
    ratings.record_observations(store, main, {'youtube-copy': 'LIKE'}, source='sync', now=10)
    remote = FakeClient()
    app = create_app(store, lambda: {main: remote}, now_fn=lambda: 100, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        actions = [
            (f'/track/recording/{recording}/rating', {'status': 'INDIFFERENT', 'advance': 'false'}),
            ('/now-playing/rate', {'videoId': 'youtube-copy', 'action': 'like', 'likeStatus': 'LIKE'}),
            (f'/track/recording/{recording}/rating', {'status': 'INDIFFERENT', 'advance': 'false'}),
            (f'/track/recording/{recording}/rating', {'status': 'LIKE', 'advance': 'false'}),
        ]
        for url, data in actions:
            response = client.post(url, **({'json': data} if url == '/now-playing/rate' else {'data': data}))
            assert response.status_code == 200
            expected = 'LIKE' if data.get('status') == 'LIKE' or data.get('likeStatus') == 'LIKE' else 'INDIFFERENT'
            assert client.get(f'/track/recording/{recording}/rating').json()['status'] == expected
            assert ratings.main_rating(store, 'youtube-copy')['status'] == expected
            eventually(lambda: store.tracks.repository.device_rating('local-song') == expected)
            rows = store.charts.registered_album_tracks(['local-song'])
            assert len(rows) == 1 and rows[0]['liked'] == (expected == 'LIKE')
            assert store.tracks.repository.device_rating('local-song') == expected
        # Removing the original provider Like clears it once. Later device
        # hearts need not manufacture new provider observations, and a sync of
        # that neutral provider state must preserve the shared device heart.
        eventually(lambda: remote.rated == [('youtube-copy', 'INDIFFERENT')])
        ratings.record_observations(store, main, {'youtube-copy': 'INDIFFERENT'}, source='sync', now=101)
        assert client.get(f'/track/recording/{recording}/rating').json()['status'] == 'LIKE'


def test_liked_music_fallback_is_shared_and_explicit_unheart_wins(store, tmp_path):
    from yt_playlist.library import track_detail

    main = store.accounts.upsert_account('Main', None, True)
    entry = store.tracks.upsert_track('playlist-copy', 'Song', 'Artist', duration_s=181, available=True)
    recording = identified_local(store, tmp_path)
    liked_music = store.playlists.upsert_playlist(main, 'LM', 'Liked Music', 1, '', 10)
    store.playlists.set_playlist_tracks(liked_music, [entry])
    track = store.tracks.recording_detail(recording)
    relationships = store.tracks.recording_relationships('playlist-copy')

    def check(expected):
        assert store.tracks.recording_rating_status(recording) == ('LIKE' if expected else 'INDIFFERENT')
        variants = track_detail.variants(store, track, relationships)
        assert len(variants) == 2 and all(row['liked'] == expected for row in variants)
        rows = store.charts.registered_album_tracks(['local-song'])
        assert len(rows) == 1 and rows[0]['liked'] == expected

    check(True)
    # A stale provider membership cannot override a confirmed neutral rating.
    ratings.record_observations(store, main, {'playlist-copy': 'INDIFFERENT'}, source='api', now=20)
    check(False)


@pytest.mark.parametrize(('initial', 'desired'), [
    ('LIKE', 'INDIFFERENT'), ('DISLIKE', 'LIKE'), ('LIKE', 'DISLIKE'), ('DISLIKE', 'INDIFFERENT')])
@pytest.mark.parametrize('remove_folder', [False, True])
def test_recording_action_changes_its_youtube_and_device_contributions(
        store, tmp_path, initial, desired, remove_folder):
    main = store.accounts.upsert_account('Main', None, True)
    recording = identified_local(store, tmp_path)
    associate(store, 'same-song', recording)
    ratings.record_observations(store, main, {'same-song': initial}, source='sync', now=10)
    remote = FakeClient()
    app = create_app(store, lambda: {main: remote}, now_fn=lambda: 100, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        url = f'/track/recording/{recording}/rating'
        music = app.state.local_music
        source = music.catalog['tracks']['local-song']
        assert music.rate('local-song', source['recordingReference'], initial, 30)
        if remove_folder:
            response = client.post('/setup/local-music/remove', data={'folder': str(tmp_path)},
                                   follow_redirects=False)
            assert response.status_code == 303
            assert store.tracks.recording_detail(recording)['rating_local_id'] is None
        assert client.get(url).json()['status'] == initial
        response = client.post(url, data={'status': desired, 'advance': 'false'})
        assert response.status_code == 200 and response.json()['ok'] is True
        assert client.get(url).json()['status'] == desired
        eventually(lambda: store.tracks.item_rating(main, 'same-song')['status'] == desired)
        assert store.tracks.repository.device_rating('local-song') == desired
        eventually(lambda: remote.rated == [('same-song', desired)])
        key = store.tracks.recording_detail(recording)['identity_key']
        assert store.tracks.recording_ratings({key})[key].status == desired


def test_recording_rating_changes_only_main_accounts_exact_copies(store, tmp_path):
    main = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'other', False)
    recording = identified_local(store, tmp_path)
    for video in ('same-one', 'same-two'):
        associate(store, video, recording)
    _, unrelated, _ = _video(store, 'unrelated')
    ratings.record_observations(store, main,
        {'same-one': 'DISLIKE', 'same-two': 'LIKE', 'unrelated': 'DISLIKE'}, source='sync', now=10)
    ratings.record_observations(store, other, {'same-one': 'DISLIKE'}, source='sync', now=10)
    remote, other_remote = FakeClient(), FakeClient()
    app = create_app(store, lambda: {main: remote, other: other_remote}, now_fn=lambda: 100, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        response = client.post(f'/track/recording/{recording}/rating',
                               data={'status': 'INDIFFERENT', 'advance': 'false'})
        assert response.json()['ok'] is True
        eventually(lambda: remote.rated == [('same-one', 'INDIFFERENT'), ('same-two', 'INDIFFERENT')])
        assert other_remote.rated == []
        assert store.tracks.item_rating(other, 'same-one') == {
            'status': 'DISLIKE', 'source': 'sync', 'observed_at': 10}
        assert store.tracks.item_rating(main, 'unrelated')['status'] == 'DISLIKE'
        # The established aggregate keeps other accounts' contributions. A
        # recording action is not permission to erase their ratings.
        assert client.get(f'/track/recording/{recording}/rating').json()['status'] == 'DISLIKE'
        assert unrelated != recording


def test_playing_brand_gets_the_active_video_even_with_a_local_copy(store, tmp_path):
    main = store.accounts.upsert_account('Main', None, True)
    brand = store.accounts.upsert_account('Band', 'band', False)
    recording = identified_local(store, tmp_path)
    associate(store, 'other-copy', recording)
    associate(store, 'playing-copy', recording)
    clients = {main: FakeClient()}
    app = create_app(store, lambda: clients, background_work=False)
    ctx = app.state.ctx
    ctx.bridge.now_playing = {'video_id': 'playing-copy', 'brand_known': True, 'brand_id': 'band'}
    with TestClient(app, base_url='http://localhost') as client:
        result = client.post(f'/track/recording/{recording}/rating', data={
            'status': 'DISLIKE', 'advance': 'false', 'player_video': 'playing-copy', 'player_brand': 'band'})
        assert result.json()['status'] == 'DISLIKE'
        assert store.tracks.item_rating(brand, 'playing-copy')['status'] == 'DISLIKE'
        assert store.tracks.item_rating(main, 'playing-copy') is None
        assert store.tracks.item_rating(brand, 'other-copy') is None
        ctx.bridge.now_playing = {'video_id': 'other-copy', 'brand_known': True, 'brand_id': ''}
        clients[brand] = FakeClient()
        ctx.background_jobs.wake('rating delivery')
        eventually(lambda: clients[brand].rated == [('playing-copy', 'DISLIKE')])
        assert clients[main].rated == []


@pytest.mark.parametrize(('video', 'brand'), [('other-song', 'band'), ('song', 'unknown')])
def test_stale_player_target_cannot_redirect_a_rating(store, video, brand):
    main = store.accounts.upsert_account('Main', None, True)
    band = store.accounts.upsert_account('Band', 'band', False)
    _, recording, _ = _video(store, 'song')
    _video(store, 'other-song')
    clients = {main: FakeClient(), band: FakeClient()}
    app = create_app(store, lambda: clients, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        response = client.post(f'/track/recording/{recording}/rating', data={
            'status': 'LIKE', 'player_video': video, 'player_brand': brand})
        assert response.json()['status'] == 'LIKE'
        eventually(lambda: not list(store.choice_capture.file.rows(kind='recording_rating')))
        for account in clients:
            assert clients[account].rated == []
            assert store.tracks.item_rating(account, 'song') is None
            assert store.tracks.item_rating(account, 'other-song') is None


def test_rejected_remote_rating_keeps_local_intent_and_pending_delivery(store, tmp_path):
    main = store.accounts.upsert_account('Main', None, True)
    recording = identified_local(store, tmp_path)
    associate(store, 'same-song', recording)
    ratings.record_observations(store, main, {'same-song': 'DISLIKE'}, source='sync', now=10)

    class Rejected(FakeClient):
        def rate_song(self, video, status):
            self.rated.append((video, status))
            return {'status': 'STATUS_FAILED'}

    remote = Rejected()
    app = create_app(store, lambda: {main: remote}, now_fn=lambda: 100, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        music = app.state.local_music
        reference = music.catalog['tracks']['local-song']['recordingReference']
        assert music.rate('local-song', reference, 'DISLIKE', 30)
        url = f'/track/recording/{recording}/rating'
        assert client.post(url, data={'status': 'LIKE'}).json() == {
            'ok': True, 'recording_id': recording, 'status': 'LIKE'}
        assert client.get(url).json()['status'] == 'LIKE'
        eventually(lambda: store.tracks.repository.device_rating('local-song') == 'LIKE')
        assert store.tracks.item_rating(main, 'same-song')['status'] == 'LIKE'
        eventually(lambda: bool(remote.rated))
        assert remote.rated == [('same-song', 'LIKE')]
        assert list(store.choice_capture.file.rows(kind='recording_rating'))


@pytest.mark.parametrize('youtube_status', ['LIKE', 'DISLIKE'])
def test_recording_action_emits_one_command_for_device_and_youtube_change(store, tmp_path, youtube_status, monkeypatch):
    main = store.accounts.upsert_account('Main', None, True)
    recording = identified_local(store, tmp_path)
    associate(store, 'same-song', recording)
    ratings.record_observations(store, main, {'same-song': youtube_status}, source='sync', now=10)
    app = create_app(store, lambda: {main: FakeClient()}, now_fn=lambda: 100, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        music = app.state.local_music
        reference = music.catalog['tracks']['local-song']['recordingReference']
        assert music.rate('local-song', reference, 'DISLIKE', 30)
        emitted = []
        commands = app.state.ctx.custom_commands
        monkeypatch.setattr(commands, 'interested', lambda *_: True)
        monkeypatch.setattr(commands, 'emit', lambda kind, **context: emitted.append((kind, context)))
        assert client.post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'}).json()['ok']
        eventually(lambda: [kind for kind, context in emitted if kind == 'like'] == ['like'])


def test_recording_action_keeps_the_matching_playback_context(store, tmp_path):
    main = store.accounts.upsert_account('Main', None, True)
    recording = identified_local(store, tmp_path)
    associate(store, 'same-song', recording)
    ratings.record_observations(store, main, {'same-song': 'DISLIKE'}, source='sync', now=10)
    app = create_app(store, lambda: {main: FakeClient()}, now_fn=lambda: 100, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        app.state.ctx.bridge.now_playing = {'video_id': 'same-song', 'brand_known': True,
                                           'brand_id': '', 'playlist_ytm_id': 'on-air-context'}
        assert client.post(f'/track/recording/{recording}/rating',
                           data={'status': 'LIKE', 'advance': 'false'}).json()['ok']
        query = "SELECT playlist_ytm_id FROM player_events WHERE kind='confirmed_rating' AND video_id='same-song'"
        eventually(lambda: store.conn.execute(query).fetchone() is not None)
        event = store.conn.execute(query).fetchone()
        assert event is not None and event['playlist_ytm_id'] == 'on-air-context'


def test_concurrent_recording_actions_stay_ordered_through_device_publication(file_backed_store, tmp_path, monkeypatch):
    store = file_backed_store
    main = store.accounts.upsert_account('Main', None, True)
    recording = identified_local(store, tmp_path)
    associate(store, 'same-song', recording)
    ratings.record_observations(store, main, {'same-song': 'DISLIKE'}, source='sync', now=10)
    remote = FakeClient()
    app = create_app(store, lambda: {main: remote}, now_fn=lambda: 100, background_work=False)
    with TestClient(app, base_url='http://localhost') as client, ThreadPoolExecutor() as requests:
        entered, release = Event(), Event()
        submitted = []
        submit = app.state.ctx.work.submit

        def queued(*args, **kwargs):
            future = submit(*args, **kwargs)
            submitted.append(future)
            return future

        def current_write():
            with store._lock:
                entered.set()
                assert release.wait(10)

        writer = app.state.ctx.work.submit(current_write)
        try:
            assert entered.wait(5)
            monkeypatch.setattr(app.state.ctx.work, 'submit', queued)
            url = f'/track/recording/{recording}/rating'
            def post_rating(desired):
                return TestClient(app, base_url='http://localhost').post(url, data={'status': desired})

            responses = []
            for count, status in enumerate(('LIKE', 'INDIFFERENT'), 1):
                responses.append(requests.submit(post_rating, status))
                eventually(lambda: len(submitted) == count)
                assert not responses[-1].done()
            assert list(store.choice_capture.file.rows(kind='recording_rating')) == []
            assert client.get(url).json()['status'] == 'DISLIKE'
        finally:
            release.set()
        writer.result(15)
        assert [response.result(15).json()['status'] for response in responses] == ['LIKE', 'INDIFFERENT']
        eventually(lambda: store.tracks.repository.device_rating('local-song') == 'INDIFFERENT')
        eventually(lambda: remote.rated and remote.rated[-1] == ('same-song', 'INDIFFERENT'))
        assert store.tracks.item_rating(main, 'same-song')['status'] == 'INDIFFERENT'
        assert store.tracks.repository.device_rating('local-song') == 'INDIFFERENT'
