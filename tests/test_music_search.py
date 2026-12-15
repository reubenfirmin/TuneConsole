"""Native song saves retain ownership, account scope and uncertain-write safety."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from anyio import fail_after
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.home_fixture_support import without_metadata_providers
from tests.store_fixture_support import (
    bounded_consumer_schema, uncontended_file_consumer_store as store, without_query_timing,
)
from yt_playlist.rec import artist_start
from yt_playlist.web.app import create_app

pytestmark = pytest.mark.usefixtures('without_metadata_providers', 'without_query_timing')


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema_unguarded):
    return _pristine_empty_schema_unguarded


@pytest.fixture(autouse=True)
def routes(monkeypatch):
    from fastapi import APIRouter
    from yt_playlist.web import app
    from yt_playlist.web.routes import app_update, home, search
    monkeypatch.setattr(app, 'build_all', lambda ctx: [app_update.build(ctx), home.build(ctx), search.build(ctx)])
    monkeypatch.setattr(app, 'build_bridge_route', lambda ctx: APIRouter())
    monkeypatch.setattr(app, '_install_idle_shutdown', lambda *args: None)


class SongCatalog(FakeClient):
    def __init__(self):
        super().__init__()
        self.saved = set()
        self.writes = []
        self.uncertain = False
        self.missing_ack = False

    def search(self, query, filter='songs', limit=12, ignore_spelling=False):
        if filter == 'artists':
            return []
        return [dict(videoId='exact-song', title='A favorite song',
                     artists=[{'name': 'Favorite artist', 'id': 'UCfavorite'}],
                     album={'name': 'Favorite album', 'id': 'MPREfavorite'}, duration='3:42',
                     thumbnails=[{'url': 'https://example.com/song.jpg'}],
                     inLibrary='exact-song' in self.saved,
                     feedbackTokens={'add': 'private-add-token', 'remove': 'private-remove-token'})]

    def edit_song_library_status(self, tokens):
        self.writes.append(tokens)
        if self.uncertain:
            raise TimeoutError('Lost response')
        if tokens == ['private-remove-token']:
            self.saved.discard('exact-song')
        else:
            self.saved.add('exact-song')
        return {} if self.missing_ack else {'feedbackResponses': [{'isProcessed': True}]}


class EntityCatalog(SongCatalog):
    identities = {'artist': 'UCfavorite', 'album': 'MPREfavorite', 'playlist': 'VLPLfavorite'}

    def __init__(self):
        super().__init__()
        self.members = set()
        self.entity_writes = []
        self.outcome = 'confirmed'

    def search(self, query, filter='songs', **kwargs):
        if filter is not None:
            return super().search(query, filter=filter, **kwargs)
        return [dict(resultType=kind, browseId=browse, artist='Favorite artist', title='Favorite ' + kind,
                     inLibrary=kind in self.members, subscribed=kind in self.members)
                for kind, browse in self.identities.items()]

    def get_artist(self, browse):
        assert browse == 'UCfavorite'
        return dict(name='Favorite artist', channelId='UCsubscription', subscribed='artist' in self.members)

    def get_album(self, browse):
        assert browse == 'MPREfavorite'
        return dict(title='Favorite album', audioPlaylistId='OLAKfavorite',
                    artists=[{'name': 'Favorite artist', 'id': 'UCfavorite'}],
                    likeStatus='LIKE' if 'album' in self.members else 'INDIFFERENT', tracks=[])

    def get_playlist(self, playlistId, limit=100):
        if playlistId != 'PLfavorite':
            return super().get_playlist(playlistId, limit=limit)
        return dict(title='Favorite playlist', trackCount=1, tracks=[super().search('favorite')[0]])

    def get_library_playlists(self, limit=25):
        assert limit is None
        return [dict(playlistId='PLfavorite', title='Favorite playlist')] if 'playlist' in self.members else []

    def _entity_write(self, kind, target):
        from yt_playlist.integrations.youtube_music import YouTubeMusicUnavailable
        if self.outcome == 'not-dispatched':
            raise YouTubeMusicUnavailable('Not admitted', 1001., outcome='not-dispatched', mutation=True)
        self.entity_writes.append((kind, target))
        if self.outcome == 'uncertain':
            raise TimeoutError('Lost response')
        if self.outcome == 'confirmed':
            self.members.add(kind)
        return {}  # Empty acknowledgement alone never establishes success.

    def subscribe_artist(self, channelId):
        assert channelId == 'UCsubscription'  # Provider subscription identity differs from browse identity.
        return self._entity_write('artist', channelId)

    def rate_playlist(self, playlistId, rating):
        assert rating == 'LIKE'
        return self._entity_write('album' if playlistId == 'OLAKfavorite' else 'playlist', playlistId)


@pytest.mark.parametrize('kind', ['artist', 'album', 'playlist'])
def test_entity_save_confirms_native_membership_and_publishes_to_the_main_account(store, kind):
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    fake, unused = EntityCatalog(), EntityCatalog()
    intent = dict(kind=kind, browse_id=fake.identities[kind])
    with TestClient(app_for(store, {account: fake, other: unused}), base_url='http://127.0.0.1') as client:
        assert client.get('/search/catalog/sections?q=favorite').status_code == 200
        assert not fake.entity_writes
        assert client.post('/search/entities/save', json=intent).json() == {'state': 'saved'}
        assert client.post('/search/entities/save', json=intent).json() == {'state': 'saved'}
        row = client.get('/search/catalog/sections?q=favorite').json()[kind + 's'][0]
        assert row['library_saved'] is True and row['can_remove'] is False
    assert len(fake.entity_writes) == 1 and not unused.entity_writes
    assert not store.actions.get_pending_actions('save_catalog_entity')
    assert not store.discovery.starter_artists()  # Subscriptions do not silently select onboarding picks.
    if kind == 'album':
        assert store.collection.saved_album_owners('MPREfavorite')['MPREfavorite'][0]['account_id'] == account
    elif kind == 'playlist':
        playlist = next(p for p in store.playlists.get_playlists() if p.provider_playlist_id == 'PLfavorite')
        assert playlist.account_id == account
        assert [t['video_id'] for t in store.charts.playlist_tracks_detail(playlist.id)] == ['exact-song']


@pytest.mark.parametrize('kind', ['artist', 'album', 'playlist'])
def test_uncertain_entity_save_survives_restart_and_never_replays(store, kind):
    account = store.accounts.upsert_account('main', None, True)
    fake = EntityCatalog()
    fake.outcome = 'uncertain'
    intent = dict(kind=kind, browse_id=fake.identities[kind])
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        assert client.post('/search/entities/save', json=intent).json()['state'] == 'pending'
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        row = client.get('/search/catalog/sections?q=favorite').json()[kind + 's'][0]
        assert row['action_state'] == 'pending'
        assert client.post('/search/entities/save', json=intent).json()['state'] == 'pending'
        if kind == 'playlist':
            assert client.post('/search/entities/save', json={**intent, 'browse_id': 'PLfavorite'}).json()['state'] == 'pending'
        fake.members.add(kind)
        assert client.post('/search/entities/save', json={**intent, 'check': True}).json()['state'] == 'saved'
    assert len(fake.entity_writes) == 1


@pytest.mark.parametrize('kind', ['artist', 'album', 'playlist'])
def test_entity_empty_ack_needs_membership_and_known_non_dispatch_allows_explicit_retry(store, kind):
    account = store.accounts.upsert_account('main', None, True)
    fake = EntityCatalog()
    intent = dict(kind=kind, browse_id=fake.identities[kind])
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        fake.outcome = 'not-dispatched'
        assert client.post('/search/entities/save', json=intent).json()['state'] == 'retry'
        fake.outcome = 'empty-ack'
        assert client.post('/search/entities/save', json=intent).json()['state'] == 'pending'
        assert client.post('/search/entities/save', json={**intent, 'check': True}).json()['state'] == 'pending'
        fake.members.add(kind)
        assert client.post('/search/entities/save', json={**intent, 'check': True}).json()['state'] == 'saved'
    assert len(fake.entity_writes) == 1


def test_entity_save_refuses_unidentified_membership_and_disconnected_main(store):
    main = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    fake = EntityCatalog()
    intent = dict(kind='artist', browse_id='UCfavorite')
    with TestClient(app_for(store, {other: fake}), base_url='http://127.0.0.1') as client:
        assert client.post('/search/entities/save', json=intent).status_code == 422
    fake.get_artist = lambda browse: {'name': 'Favorite artist', 'channelId': 'UCsubscription'}
    with TestClient(app_for(store, {main: fake}), base_url='http://127.0.0.1') as client:
        assert client.post('/search/entities/save', json=intent).status_code == 422
        assert client.post('/search/entities/save', json={**intent, 'browse_id': 'https://example.com'}).status_code == 422
    assert not fake.entity_writes


def test_confirmed_remote_entity_recovers_a_failed_local_publication_without_another_write(store):
    account = store.accounts.upsert_account('main', None, True)
    fake = EntityCatalog()
    app = app_for(store, {account: fake})
    entities = app.state.ctx.music_search().entities
    publish = entities.publish

    def interrupted(*args):
        raise OSError('Publication interrupted')

    entities.publish = interrupted
    intent = dict(kind='album', browse_id='MPREfavorite')
    with TestClient(app, base_url='http://127.0.0.1') as client:
        assert client.post('/search/entities/save', json=intent).json()['state'] == 'pending'
        assert 'album' in fake.members
        assert not store.collection.saved_album_ids()
        entities.publish = publish
        assert client.post('/search/entities/save', json={**intent, 'check': True}).json()['state'] == 'saved'
    assert len(fake.entity_writes) == 1
    assert store.collection.saved_album_ids()


def app_for(store, clients):
    return create_app(store, lambda: clients, now_fn=lambda: 1000., background_work=False)


def wait_for_projection(read, expected, store=None, *, timeout=5):
    """Run the observation worker's turns (the app here has no background jobs) until the read matches."""
    from yt_playlist.composition import playback_feedback
    deadline = time.monotonic() + timeout
    while True:
        if store is not None:
            playback_feedback.drain(store)
        result = read()
        if result == expected or time.monotonic() >= deadline:
            assert result == expected
            return result
        time.sleep(.01)


@pytest.mark.parametrize('source,outcome', [('catalog', 'playing'), ('library', 'playing'),
                                           ('catalog', 'unavailable')])
def test_search_play_uses_the_shared_recording_player_and_only_counts_confirmed_starts(store, monkeypatch, source, outcome):
    from yt_playlist.rec import choice_evidence
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, music_api, search, track
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [
        module.build(ctx) for module in (app_update, music_api, search, track)])
    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    search_rows = fake.search
    fake.search = lambda *args, **kwargs: [{**row, 'year': '2001'} for row in search_rows(*args, **kwargs)]
    async def playback_command(socket):
        with fail_after(5):
            message = await socket._send_rx.receive()
        return json.loads(message['text'])
    action = str(uuid4())
    if source == 'library':
        store.tracks.upsert_track('exact-song', 'A favorite song', 'Favorite artist')
        recording = store.tracks.recording_for_source('exact-song')
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        with client.websocket_connect('/api/music/player', headers={'host': '127.0.0.1'}) as socket:
            with ThreadPoolExecutor(max_workers=1) as executor:
                if source == 'catalog':
                    future = executor.submit(client.post, '/search/songs/play', json={
                        'video_id': 'exact-song', 'query': 'favorite', 'action_id': action})
                else:
                    future = executor.submit(client.post, '/api/music/play', json={
                        'kind': 'track', 'id': recording, 'origin': 'search', 'action_id': action})
                try:
                    command = socket.portal.call(playback_command, socket)
                except TimeoutError:
                    if future.done():
                        response = future.result()
                        pytest.fail(f'Playback returned {response.status_code}: {response.text}')
                    raise
                entry = command['entries'][0]
                recording = store.tracks.recording_for_source('exact-song')
                assert entry['recordingId'] == recording
                assert entry['listeningChoice'] == 'search:' + action
                assert choice_evidence.compile_report(store, 1001)['intent']['rows']['search']['songs_played'] == 0
                socket.send_json({'id': command['id'], 'status': outcome})
                assert future.result(timeout=5).json()['status'] == outcome
        if source == 'catalog':
            assert not store.tracks.library_identity_key_for_video('exact-song')
            source_id = store.tracks.track_ids_for_videos(['exact-song'])['exact-song']
            assert store.enrichment_state.source_observation(
                source_id, 'youtube', 'release', 'MPREfavorite', 'year') == '2001'
        wait_for_projection(lambda: choice_evidence.compile_report(store, 1001)['intent']['rows']['search'],
                            dict(days=1, sessions=1, songs_played=int(outcome == 'playing'),
                                 finished=0, skipped=0, liked=0), store)
        if outcome == 'playing':
            response = client.post(f'/track/recording/{recording}/rating', data={
                'status': 'LIKE', 'advance': 'false', 'listening_choice': entry['listeningChoice']})
            assert response.json()['ok'] is True
            wait_for_projection(lambda: choice_evidence.compile_report(store, 1002)['intent']['rows']['search'],
                                dict(days=1, sessions=1, songs_played=1, finished=0, skipped=0, liked=1), store)
    assert not fake.writes


def test_search_save_reconciliation_keeps_the_original_choice_after_restart(store):
    from yt_playlist.rec import choice_evidence
    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    fake.uncertain = True
    original = str(uuid4())
    intent = {'video_id': 'exact-song', 'query': 'favorite', 'action_id': original}
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        assert client.post('/search/songs/save', json=intent).json()['state'] == 'pending'
    fake.saved.add('exact-song')
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        checking = {**intent, 'check': True, 'action_id': str(uuid4())}
        assert client.post('/search/songs/save', json=checking).json()['state'] == 'saved'
        assert client.post('/search/songs/save', json=checking).json()['state'] == 'saved'
        wait_for_projection(lambda: choice_evidence.compile_report(store, 1001)['intent']['rows']['search'],
                            dict(days=1, sessions=1, songs_played=0, finished=0, skipped=0, liked=0), store)
        offer = next(row for row in store.rec_ledger.evidence().records('opportunity') if row['format'] == 'search')
        assert offer['id'] == 'search:' + original
    assert len(fake.writes) == 1


def test_catalog_keeps_the_identified_artist_from_a_native_top_result(store):
    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    original = fake.search

    def search(query, filter='songs', **kwargs):
        if filter is not None:
            return original(query, filter=filter, **kwargs)
        # Shape observed in a read-only native search for "shpongle".
        return [dict(category='Top result', resultType='artist', subscribers='130K',
                     artists=[{'name': 'Shpongle', 'id': 'UCcN7KaN9M7ne22klvNUB7Mw'}]),
                dict(resultType='artist', browseId='UCnIasz5o3qoIllWu-SiL67w', artist='Hallucinogen')]

    fake.search = search
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        response = client.get('/search/catalog/sections?q=shpongle')
        assert response.status_code == 200
        artists = response.json()['artists']
        shpongle = next((row for row in artists if row['browse_id'] == 'UCcN7KaN9M7ne22klvNUB7Mw'), None)
        assert shpongle is not None, artists
        assert shpongle['title'] == 'Shpongle' and shpongle['can_add'] is True
        assert shpongle['href'] == '/artist?browse=UCcN7KaN9M7ne22klvNUB7Mw'
        assert shpongle['play_url'] == 'https://music.youtube.com/browse/UCcN7KaN9M7ne22klvNUB7Mw'
    assert not fake.writes and not fake.rated


@pytest.mark.parametrize('credits', [
    [], [None], ['Shpongle'], {'name': 'Shpongle', 'id': 'UCshpongle'},
    [{'name': 'Shpongle'}], [{'id': 'UCshpongle'}],
    [{'name': 'Shpongle', 'id': 'MPREwrong'}],
    [{'name': 'Shpongle', 'id': 'UCshpongle'}, {'name': 'Other artist', 'id': 'UCotherartist'}],
])
def test_top_artist_results_do_not_guess_missing_or_ambiguous_identities(credits):
    from yt_playlist.util.music_catalog import artist
    assert artist({'resultType': 'artist', 'title': 'Shpongle', 'artists': credits}) is None


def test_search_and_confirmed_save_without_liking_and_without_provider_tokens(store):
    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        response = client.get('/search/catalog?q=favorite')
        assert response.status_code == 200
        assert response.json()['songs'][0]['owned'] is False
        assert 'private-add-token' not in response.text
        saved = client.post('/search/songs/save', json={'video_id': 'exact-song', 'query': 'favorite'})
        assert saved.json()['state'] == 'saved'
        assert client.get('/search/catalog?q=favorite').json()['songs'][0]['owned'] is True
        assert 'A favorite song' in client.get('/search/omni?q=favorite%20artist%20song').text
        # Repeated clicks and stale rendered results cannot send a second write.
        assert client.post('/search/songs/save', json={'video_id': 'exact-song', 'query': 'favorite'}).json()['state'] == 'saved'
    assert fake.writes == [['private-add-token']]
    assert fake.rated == []
    detail = store.tracks.track_detail('exact-song')
    assert detail['title'] == 'A favorite song'
    assert detail['duration_s'] == 222
    assert detail['playlists'] == []
    action = store.actions.get_actions()[0]
    assert action.status == 'executed'
    assert 'private-add-token' not in action.params_json


def test_catalog_sections_keep_native_identities_and_do_not_acquire_results(store):
    account = store.accounts.upsert_account('main', None, True)
    fake, calls = SongCatalog(), []
    original = fake.search

    def search(query, **kwargs):
        calls.append(kwargs['filter'])
        if kwargs['filter'] is not None:
            return original(query, **kwargs)
        return [
            {'resultType': 'artist', 'artist': 'Favorite artist', 'browseId': 'UCfavorite', 'shuffleId': 'RDAOshuffle'},
            {'resultType': 'artist', 'artist': 'Duplicate', 'browseId': 'UCfavorite'},
            {'resultType': 'album', 'title': 'Favorite album', 'browseId': 'MPREfavorite', 'artist': 'Favorite artist', 'year': '2000'},
            {'resultType': 'playlist', 'title': 'Evening mix', 'browseId': 'VLPLfavorite', 'author': {'name': 'Curator'}},
            {'resultType': 'video', 'videoId': 'not-a-song', 'title': 'A video'},
            {'resultType': 'album', 'browseId': 'https://example.com', 'title': 'Invalid identity'},
            {'resultType': 'artist', 'browseId': 'MPREwrong', 'artist': 'Not an artist'},
        ]

    fake.search = search
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        sections = client.get('/search/catalog/sections?q=favorite').json()
        assert [row['name'] for row in sections['artists']] == ['Favorite artist']
        assert sections['artists'][0]['play_url'] == 'https://music.youtube.com/playlist?list=RDAOshuffle'
        assert sections['artists'][0]['href'] == '/artist?browse=UCfavorite'
        assert sections['albums'][0]['play_url'] == 'https://music.youtube.com/browse/MPREfavorite'
        assert sections['albums'][0]['sub'] == 'Favorite artist · 2000'
        assert sections['playlists'][0]['play_url'] == 'https://music.youtube.com/playlist?list=PLfavorite'
        assert sections['playlists'][0]['sub'] == 'Curator'
        assert client.get('/search/catalog?q=favorite').json()['songs'][0]['video_id'] == 'exact-song'
        assert client.get('/search/catalog/sections?q=favorite').json() == sections
    assert calls == [None, 'songs']
    assert not store.tracks.library_identity_key_for_video('exact-song')
    assert not fake.writes and not fake.rated


def test_toggle_removes_standalone_save_but_blocks_playlist_owned_removal(store):
    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    intent = {'video_id': 'exact-song', 'query': 'favorite'}
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        assert client.post('/search/songs/save', json=intent).json()['state'] == 'saved'
        assert client.post('/search/songs/save', json={**intent, 'saved': False}).json()['state'] == 'removed'
        assert not store.tracks.library_identity_key_for_video('exact-song')
        assert 'A favorite song' not in client.get('/search/omni?q=favorite%20artist%20song').text
        assert client.post('/search/songs/save', json=intent).json()['state'] == 'saved'
        playlist = store.playlists.upsert_playlist(account, 'PLowned', 'Keep this playlist', 1, '', 999.)
        store.playlists.set_playlist_tracks(playlist, [store.tracks.track_detail('exact-song')['id']])
        writes = list(fake.writes)
        result = client.post('/search/songs/save', json={**intent, 'saved': False}).json()
        assert result['state'] == 'saved' and result['can_remove'] is False
        assert store.tracks.library_identity_key_for_video('exact-song')
        assert len(store.charts.playlist_tracks_detail(playlist)) == 1
        result = client.get('/search/catalog?q=favorite').json()['songs'][0]
        assert result['owned'] is True and result['library_saved'] is True and result['can_remove'] is False
        assert fake.writes == writes
    assert not fake.rated


@pytest.mark.parametrize('provider_saved', [False, None])
@pytest.mark.parametrize('owner', ['playlist', 'liked', 'album'])
def test_local_song_ownership_overrides_false_or_missing_native_membership(store, provider_saved, owner):
    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    original = fake.search

    def search(*args, **kwargs):
        rows = original(*args, **kwargs)
        if provider_saved is None:
            rows[0].pop('inLibrary')
        return rows

    fake.search = search
    track = store.tracks.upsert_track('exact-song', 'A favorite song', 'Favorite artist')
    key = store.tracks.library_identity_key_for_video('exact-song')
    if owner == 'album':
        store.collection.add_saved_album({'browse': 'MPREfavorite', 'title': 'Favorite album',
                                          'artist': 'Favorite artist'}, account_id=account)
        store.collection.cache_album_tracklist('MPREfavorite', 'Favorite album', 'Favorite artist',
                                              '', [key], entries=[{'entry_id': track}])
    else:
        playlist = store.playlists.upsert_playlist(account, 'LM' if owner == 'liked' else 'PLowned',
                                                  'Liked Music' if owner == 'liked' else 'My songs', 1, '', 999.)
        store.playlists.set_playlist_tracks(playlist, [track])
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        row = client.get('/search/catalog?q=favorite').json()['songs'][0]
        assert row['owned'] is True and row['library_saved'] is provider_saved and row['can_remove'] is False
        result = client.post('/search/songs/save', json={
            'video_id': 'exact-song', 'query': 'favorite', 'saved': False}).json()
        assert result['state'] == 'saved' and result['can_remove'] is False
    assert store.tracks.library_identity_key_for_video('exact-song') == key
    assert not fake.writes and not fake.rated and not store.actions.get_pending_actions('save_song')


@pytest.mark.parametrize('provider_saved', [False, None])
def test_album_bookmark_uses_saved_release_identity_and_excludes_cached_albums(store, provider_saved):
    account = store.accounts.upsert_account('main', None, True)
    fake = EntityCatalog()
    original = fake.search

    def search(query, filter='songs', **kwargs):
        if filter is not None:
            return original(query, filter=filter, **kwargs)
        rows = [dict(resultType='album', browseId=browse, title='Same album title')
                for browse in ['MPREfavorite', 'MPREcached', 'MPREanother']]
        if provider_saved is False:
            for row in rows:
                row['inLibrary'] = False
        return rows

    fake.search = search
    store.collection.add_saved_album({'browse': 'MPREfavorite', 'title': 'Same album title',
                                      'artist': 'Favorite artist'}, account_id=account)
    store.collection.ensure_album_identity('MPREcached')
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        rows = client.get('/search/catalog/sections?q=favorite').json()['albums']
    assert [(row['browse_id'], row['owned']) for row in rows] == [
        ('MPREfavorite', True), ('MPREcached', False), ('MPREanother', False)]
    assert all(row['library_saved'] is provider_saved for row in rows)
    assert not fake.entity_writes and not fake.writes


@pytest.mark.parametrize('phase', ['search', 'dispatch', 'pending'])
def test_removal_rechecks_ownership_acquired_while_the_action_is_running(store, phase):
    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    intent = {'video_id': 'exact-song', 'query': 'favorite'}
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        assert client.post('/search/songs/save', json=intent).json()['state'] == 'saved'

        def retain():
            playlist = store.playlists.upsert_playlist(account, 'PLnew', 'New owner', 1, '', 1001.)
            store.playlists.set_playlist_tracks(playlist, [store.tracks.track_detail('exact-song')['id']])

        if phase == 'search':
            original = fake.search

            def search(*args, **kwargs):
                retain()
                return original(*args, **kwargs)

            fake.search = search
        elif phase == 'dispatch':
            original = fake.edit_song_library_status

            def write(tokens):
                retain()
                return original(tokens)

            fake.edit_song_library_status = write
        else:
            fake.uncertain = True
            assert client.post('/search/songs/save', json={**intent, 'saved': False}).json()['state'] == 'pending'
            retain()
            assert client.post('/search/songs/save', json={**intent, 'check': True}).json()['state'] == 'pending'
            fake.saved.clear()
        result = client.post('/search/songs/save', json={**intent, 'saved': False}).json()
        assert result['state'] == 'saved' and result['owned'] is True and result['can_remove'] is False
    assert store.tracks.library_identity_key_for_video('exact-song')
    assert len(fake.writes) == (1 if phase == 'search' else 2)
    assert not fake.rated and not store.actions.get_pending_actions('save_song')


def test_uncertain_removal_only_reconciles_after_restart(store):
    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    intent = {'video_id': 'exact-song', 'query': 'favorite'}
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        assert client.post('/search/songs/save', json=intent).json()['state'] == 'saved'
        fake.uncertain = True
        assert client.post('/search/songs/save', json={**intent, 'saved': False}).json()['state'] == 'pending'
    assert store.tracks.library_identity_key_for_video('exact-song')
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        row = client.get('/search/catalog?q=favorite').json()['songs'][0]
        assert row['action_state'] == 'pending' and row['pending_saved'] is False
        assert client.post('/search/songs/save', json={**intent, 'saved': False}).json()['state'] == 'pending'
        fake.saved.clear()
        assert client.post('/search/songs/save', json={**intent, 'check': True}).json()['state'] == 'removed'
    assert not store.tracks.library_identity_key_for_video('exact-song')
    assert fake.writes == [['private-add-token'], ['private-remove-token']]


def test_interrupted_song_admission_keeps_the_onboarding_draft_and_reconciles_without_replay(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    store.settings.set_setting('last_sync_at', '999')
    fake = SongCatalog()
    intent = {'video_id': 'exact-song', 'query': 'favorite', 'onboarding': True}

    def interrupted(*args):
        raise OSError('Pick publication interrupted')

    with monkeypatch.context() as patch:
        patch.setattr(artist_start, 'remember_song', interrupted)
        with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
            assert client.post('/search/songs/save', json=intent).json()['state'] == 'pending'
    assert store.tracks.library_identity_key_for_video('exact-song')
    assert artist_start.required(store)
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        assert client.post('/search/songs/save', json={**intent, 'check': True}).json()['state'] == 'saved'
        state = client.get('/home/onboard/artists/state').json()
        assert [row['video_id'] for row in state['saved_songs']] == ['exact-song']
        assert state['ready'] and not state['complete']
    assert fake.writes == [['private-add-token']]


def test_known_non_dispatched_save_can_be_retried(store):
    from yt_playlist.integrations.youtube_music import YouTubeMusicUnavailable

    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    write = fake.edit_song_library_status

    def refuse(tokens):
        raise YouTubeMusicUnavailable('Not admitted', 1001., outcome='not-dispatched', mutation=True)

    fake.edit_song_library_status = refuse
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        intent = {'video_id': 'exact-song', 'query': 'favorite'}
        assert client.post('/search/songs/save', json=intent).json()['state'] == 'retry'
        fake.edit_song_library_status = write
        assert client.post('/search/songs/save', json=intent).json()['state'] == 'saved'
    assert fake.writes == [['private-add-token']]


@pytest.mark.parametrize('refinement_available', [True, False])
def test_mixed_query_ranks_original_artist_above_covers_and_recovers_missing_title(store, refinement_available):
    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    calls = []

    def search(query, **kwargs):
        calls.append(query)
        if query == '"my life" Bon Jovi':
            if not refinement_available:
                raise TimeoutError('Refinement unavailable')
            return [dict(videoId='bon-original', title='It’s My Life', artists=[{'name': 'Bon Jovi'}]),
                    dict(videoId='bon-remix', title="It's My Life (Remix)", artists=[{'name': 'Bon Jovi'}])]
        return [dict(videoId='cover-song', title="It's My Life (Made famous by Bon Jovi)", artists=[{'name': 'Heaven is Shining'}]),
                dict(videoId='bon-other', title='Raise Your Hands', artists=[{'name': 'Bon Jovi'}])]

    fake.search = search
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        rows = client.get('/search/catalog?q=bon%20jovi%20my%20life').json()['songs']
    if refinement_available:
        assert [row['video_id'] for row in rows[:2]] == ['bon-original', 'bon-remix']
    else:
        assert {row['video_id'] for row in rows} == {'cover-song', 'bon-other'}
    assert calls == ['bon jovi my life', '"my life" Bon Jovi']


def test_unknown_save_survives_restart_and_only_reconciles(store):
    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    fake.uncertain = True
    intent = {'video_id': 'exact-song', 'query': 'favorite'}
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        assert client.post('/search/songs/save', json=intent).json()['state'] == 'pending'
    assert not store.tracks.library_identity_key_for_video('exact-song')
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        row = client.get('/search/catalog?q=favorite').json()['songs'][0]
        assert row['action_state'] == 'pending' and row['pending_saved'] is True
        assert client.post('/search/songs/save', json=intent).json()['state'] == 'pending'
        fake.saved.add('exact-song')  # the original remote request eventually becomes observable
        assert client.post('/search/songs/save', json={**intent, 'check': True}).json()['state'] == 'saved'
    assert len(fake.writes) == 1
    assert store.tracks.library_identity_key_for_video('exact-song')
    assert not store.actions.get_pending_actions('save_song')


def test_catalog_pending_save_matches_both_account_and_video(store):
    account = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    for owner, video in [(other, 'exact-song'), (account, 'other-video')]:
        params = dict(account_id=owner, query='favorite', song={'video_id': video}, onboarding=False, saved=False)
        store.actions.record_action('save_song', json.dumps(params), '{}', 'pending', '{}', 1000.)
    fake = SongCatalog()
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        row = client.get('/search/catalog?q=favorite').json()['songs'][0]
        assert row['video_id'] == 'exact-song'
        assert 'action_state' not in row and 'pending_saved' not in row
    assert not fake.writes and len(store.actions.get_pending_actions('save_song')) == 2


def test_song_only_onboarding_keeps_the_draft_and_builds_exact_first_set(store):
    from yt_playlist.library.generated_acquisition import create_generated_playlist

    account = store.accounts.upsert_account('main', None, True)
    store.settings.set_setting('last_sync_at', '999')
    fake = SongCatalog()
    fake.missing_ack = True
    assert artist_start.required(store)
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        result = client.post('/search/songs/save', json={
            'video_id': 'exact-song', 'query': 'favorite', 'onboarding': True})
        assert result.json()['state'] == 'saved'
        state = client.get('/home/onboard/artists/state').json()
        assert state['selected'] == [] and state['ready'] and not state['complete']
        assert [row['video_id'] for row in state['saved_songs']] == ['exact-song']
        assert 'Start with songs or artists you love.' in client.get('/home/onboard/start').text
        preview = client.get('/home/onboard/artists/listen')
        payload = preview.text.split("data-tracks='", 1)[1].split("'", 1)[0]
        assert json.loads(payload) == preview.context['proto']['tracks']
    proto = artist_start.first_set(store, 1000)
    assert [row['video_id'] for row in proto['tracks']] == ['exact-song']
    assert artist_start.required(store)
    fake._catalog['exact-song'] = fake.search('favorite')[0]
    generated = create_generated_playlist(store, 'My first set', proto['tracks'], fake, 1001., account)
    store.history.record_play_event(account, proto['tracks'][0]['key'], 'exact-song', 1002.,
                                    playlist_ytm_id=generated['new_ytm'])
    assert not artist_start.required(store)
    store.tracks.upsert_track('exact-song', 'A favorite song', 'Favorite artist', available=False)
    assert artist_start.saved_songs(store) == []
    assert not artist_start.required(store)


def test_catalog_never_writes_through_another_connected_account(store):
    main = store.accounts.upsert_account('main', None, True)
    other = store.accounts.upsert_account('other', None, False)
    fake = SongCatalog()
    with TestClient(app_for(store, {other: fake}), base_url='http://127.0.0.1') as client:
        assert client.get('/search/catalog?q=favorite').status_code == 503
        assert client.post('/search/songs/save', json={'video_id': 'exact-song', 'query': 'favorite'}).status_code == 422
    assert fake.writes == []


def test_query_cannot_supply_a_save_token_or_an_unreturned_video(store):
    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        assert client.post('/search/songs/save', json={
            'video_id': 'another-video', 'query': 'favorite'}).json()['state'] == 'unavailable'
    assert fake.writes == []


def test_native_song_sync_imports_ownership_without_inventing_ratings_and_retries_independently(store):
    from yt_playlist.integrations.youtube_music_errors import PlaylistSnapshot
    from tests.sync_support import sync_all
    from yt_playlist.library.sync_outcomes import sync_due

    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    fake.get_library_playlists = lambda limit=None: PlaylistSnapshot()
    reads = []
    failing = False

    def saved_songs(limit=None):
        reads.append(limit)
        if failing:
            raise TimeoutError('Native song listing unavailable')
        return [{**fake.search('favorite')[0], 'likeStatus': 'LIKE'}]

    fake.get_library_songs = saved_songs
    result = sync_all(store, {account: fake}, 1000.)
    assert result['status'] == 'complete'
    assert store.tracks.library_identity_key_for_video('exact-song')
    assert store.tracks.item_rating(account, 'exact-song') is None
    progress = store.sync.state()['accounts'][str(account)]['resources']['saved_songs']
    assert progress['status'] == 'complete' and progress['last_success_at'] == 1000.
    failing = True
    result = sync_all(store, {account: fake}, 1100.)
    assert result['status'] == 'partial'
    assert result['accounts'][str(account)]['resources']['saved_songs']['status'] == 'failed'
    progress = store.sync.state()['accounts'][str(account)]['resources']['saved_songs']
    assert progress['last_success_at'] == 1000. and progress['retry_at'] > 1100.
    assert not sync_due(store, 1101., 86400.)
    sync_all(store, {account: fake}, 1101., automatic=True)
    assert reads == [None, None]
    assert store.tracks.library_identity_key_for_video('exact-song')
    failing = False
    assert sync_due(store, progress['retry_at'], 86400.)
    repaired = sync_all(store, {account: fake}, progress['retry_at'], automatic=True)
    assert repaired['status'] == 'complete' and len(reads) == 3
    assert not fake.rated


@pytest.mark.parametrize('when', ['read', 'pending', 'import', 'partial'])
def test_native_snapshot_cannot_restore_a_later_confirmed_removal(store, monkeypatch, when):
    from yt_playlist.controllers.library_synchronization import _sync_saved_songs

    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    intent = {'video_id': 'exact-song', 'query': 'favorite'}
    removal = {**intent, 'saved': False}
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        assert client.post('/search/songs/save', json=intent).json()['state'] == 'saved'
        if when == 'pending':
            fake.uncertain = True
            assert client.post('/search/songs/save', json=removal).json()['state'] == 'pending'
            fake.uncertain = False

        def remove():
            if when == 'pending':
                fake.saved.clear()
            assert client.post('/search/songs/save', json={**removal, 'check': when == 'pending'}).json()['state'] == 'removed'
            assert not store.tracks.library_identity_key_for_video('exact-song')

        def captured_listing(limit=None):
            captured = fake.search('favorite')
            if when in ('read', 'pending'):
                remove()
            if when == 'partial':
                filler = [
                    {'videoId': f'filler-{index}', 'title': f'Filler {index}',
                     'artists': [{'name': 'Filler artist', 'id': 'UCfiller'}]}
                    for index in range(24)
                ]
                return captured + filler + [{'videoId': 'missing-title'}]
            return captured

        original = store.tracks.upsert_tracks_batch
        removed_during_import = False

        def import_after_removal(*args, **kwargs):
            nonlocal removed_during_import
            if not removed_during_import:
                removed_during_import = True
                remove()
            return original(*args, **kwargs)

        fake.get_library_songs = captured_listing
        with monkeypatch.context() as patch:
            if when in ('import', 'partial'):
                patch.setattr(store.tracks, 'upsert_tracks_batch', import_after_removal)
            outcome, auth_bad = _sync_saved_songs(store, account, fake, 1001.)
        assert outcome['status'] == ('failed' if when == 'partial' else 'complete')
        assert not auth_bad
        assert not store.tracks.library_identity_key_for_video('exact-song')
        fake.get_library_songs = lambda limit=None: []
        _sync_saved_songs(store, account, fake, 1002.)
        assert not store.tracks.library_identity_key_for_video('exact-song')
        assert 'A favorite song' not in client.get('/search/omni?q=favorite%20artist%20song').text

        # A later independent native add is fresh evidence and remains importable.
        fake.saved.add('exact-song')
        fake.get_library_songs = lambda limit=None: fake.search('favorite')
        _sync_saved_songs(store, account, fake, 1003.)
        assert store.tracks.library_identity_key_for_video('exact-song')
    assert not fake.rated


def test_exact_song_and_artist_picks_combine_without_three_artist_requirement(store):
    from tests.test_artist_start import Catalog

    account = store.accounts.upsert_account('main', None, True)
    store.settings.set_setting('last_sync_at', '999')
    with TestClient(app_for(store, {account: SongCatalog()}), base_url='http://127.0.0.1') as client:
        assert client.post('/search/songs/save', json={
            'video_id': 'exact-song', 'query': 'favorite', 'onboarding': True}).json()['state'] == 'saved'
    artists = artist_start.ArtistCatalog(lambda: {account: Catalog()})
    artists.choose(store, 'UCartist0', True, 1001.)
    state = artists.state(store)
    assert state['ready'] and len(state['selected']) == 1 and not state['complete']
    tracks = artist_start.first_set(store, 1002.)['tracks']
    assert tracks[0]['video_id'] == 'exact-song'
    assert any(row['video_id'] == 'song00' for row in tracks)
    assert len({row['video_id'] for row in tracks}) == len(tracks)


def test_liking_still_admits_a_song_through_liked_music(store):
    from yt_playlist.library.ops import PlaylistOps

    account = store.accounts.upsert_account('main', None, True)
    fake = SongCatalog()
    fake._catalog['exact-song'] = fake.search('favorite')[0]
    store.tracks.observe_track_entry('exact-song', 'A favorite song', 'Favorite artist', now=999.)
    liked = store.playlists.upsert_playlist(account, 'LM', 'Liked Music', 0, '', 999.)
    assert not store.tracks.library_identity_key_for_video('exact-song')
    with TestClient(app_for(store, {account: fake}), base_url='http://127.0.0.1') as client:
        PlaylistOps(store, lambda: {account: fake}, lambda: 1000.).set_rating('exact-song', 'LIKE', acquisition={
            'title': 'A favorite song', 'artist': 'Favorite artist',
            'identity_key': store.tracks.identity_key_for_video('exact-song')})
        wait_for_projection(lambda: [row['video_id'] for row in store.charts.playlist_tracks_detail(liked)],
                            ['exact-song'], store)
        assert store.tracks.library_identity_key_for_video('exact-song')
        assert store.tracks.item_rating(account, 'exact-song')['status'] == 'LIKE'
        assert client.get('/search/catalog?q=favorite').json()['songs'][0]['owned'] is True
    assert not fake.writes


def test_song_save_handles_video_fallback_and_skips_search_choice_when_requested(store):
    account = store.accounts.upsert_account('main', None, True)
    catalog = SongCatalog()

    def video_search(query, filter='songs', limit=12, ignore_spelling=False):
        if filter == 'songs':
            return []
        if filter in (None, 'videos'):
            return [dict(videoId='altvid00001', title='Song A (Live)',
                         artists=[{'name': 'Artist X', 'id': 'UCx'}],
                         album={'name': 'Live Album', 'id': 'MPRElive'},
                         duration='4:10', resultType='video',
                         thumbnails=[{'url': 'https://example.com/alt.jpg'}],
                         inLibrary='altvid00001' in catalog.saved,
                         feedbackTokens={'add': 'private-add-token', 'remove': 'private-remove-token'})]
        return []

    catalog.search = video_search
    catalog.edit_song_library_status = lambda tokens: (
        catalog.saved.add('altvid00001') if tokens == ['private-add-token'] else catalog.saved.discard('altvid00001'),
        {'feedbackResponses': [{'isProcessed': True}]},
    )[1]

    with TestClient(app_for(store, {account: catalog}), base_url='http://127.0.0.1') as client:
        saved = client.post('/search/songs/save', json={
            'video_id': 'altvid00001', 'query': 'Song A (Live) Artist X',
            'saved': True, 'record_choice': False, 'action_id': str(uuid4()),
        })
        assert saved.status_code == 200 and saved.json()['state'] == 'saved'
        assert store.tracks.song_library_membership('altvid00001')['owned'] is True
        assert store.rec_ledger.evidence().records('response') == []
        assert store.player_events.player_events_since(0, kind='alt_version') == []

        removed = client.post('/search/songs/save', json={
            'video_id': 'altvid00001', 'query': 'Song A (Live) Artist X',
            'saved': False, 'record_choice': False,
        })
        assert removed.status_code == 200 and removed.json()['state'] == 'removed'
        assert store.tracks.song_library_membership('altvid00001')['owned'] is False
