"""Remote mutations and their local memberships must agree on the destination account."""
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient, _track
from yt_playlist.core.bridge import Bridge
from yt_playlist.web.app import create_app
from tests import road_trip_support as road_trip
from yt_playlist.controllers.road_trip_transitions import RoadTripTransitions


class Client(FakeClient):
    def get_album(self,browse_id):
        return dict(audioPlaylistId='AUDIO',title='Album',artists=[{'name':'Artist'}])

    def rate_playlist(self,playlist_id,rating):
        self.rated.append((playlist_id,rating))


@pytest.mark.parametrize('order',['main-last','main-first','main-missing'])
@pytest.mark.parametrize('operation',['home','cluster','road-trip','album','track-like'])
def test_global_mutations_keep_the_configured_main_account(store,monkeypatch,order,operation):
    other = store.accounts.upsert_account('Other','brand',False)
    main = store.accounts.upsert_account('Main',None,True)
    catalog = {'video': _track('video', 'Song', 'Artist', 120, 'Album')}
    remote_other,remote_main = Client(catalog=catalog),Client(catalog=catalog)
    mapping = {other:remote_other,main:remote_main}
    if order=='main-first':
        mapping = {main:remote_main,other:remote_other}
    elif order=='main-missing':
        mapping.pop(main)
    for iid in (main,other):
        store.playlists.upsert_playlist(iid,'LM','Likes',0,'h',1)
    store.tracks.upsert_track('video','Song','Artist','Album',120)
    key = store.tracks.identity_key_for_video('video')
    track = dict(video_id='video',title='Song',artist='Artist',album='Album')
    if operation=='home':
        url,data = '/home/generate',dict(name='Mix',tracks=json.dumps([track]))
    elif operation=='cluster':
        url,data = '/clusters/save',dict(name='Mix',keep_keys=json.dumps([key]))
    elif operation=='road-trip':
        rid = store.road_trip.save_road_trip_recipe(None,'Trip',50,[],[],30,1)
        state = dict(revision=uuid4().hex,picked=[track],picks=['video'],own_pct=50,
                     familiarity_pct=50,target_minutes=30,stats={})
        store.road_trip.save_road_trip_draft(rid,state,1)
        monkeypatch.setattr(RoadTripTransitions,'normalize',lambda self,state,*args:state)
        monkeypatch.setattr(road_trip,'draft_tracks',lambda state:state['picked'])
        url,data = f'/road_trip/draft/{rid}/save',{}
    elif operation=='album':
        store.collection.add_saved_album(dict(browse='ALBUM',title='Album'),account_id=other)
        url,data = '/collection/save-album',dict(browse_id='ALBUM')
    else:
        store.discovery.upsert_discovered_track('new|artist','new','New','Artist',None,None,None,None,'radio:seed',1)
        recording = store.tracks.recording_for_source('new')
        url,data = f'/track/recording/{recording}/rating',dict(status='LIKE')
    with TestClient(create_app(store,lambda:mapping,background_work=False,now_fn=lambda:1),
                    base_url='http://127.0.0.1') as http:
        response = http.post(url,data=data)
        assert response.status_code in {200,422,503}
        assert not remote_other.created and not remote_other.rated
        if operation in {'home','cluster','road-trip'}:
            created = [p for p in store.playlists.get_playlists() if p.provider_playlist_id!='LM']
            # Home retains the known mirror account while disconnected, so it
            # can reconcile when that same account returns.
            expected_account = main if operation == 'home' else None
            assert created and all(p.account_id == expected_account for p in created)
            for playlist in created:
                assert [entry['identity_key'] for entry in store.playlists.device_playlist(playlist.id)['entries']] == [key]
            assert response.status_code == 200
            if order == 'main-missing':
                assert not remote_main.created and not remote_main.rated
                assert all(p.provider_playlist_id is None for p in created)
        elif order=='main-missing':
            assert not remote_main.created and not remote_main.rated
            if operation == 'track-like':
                # Track ratings save locally first and retain pending remote delivery for main.
                assert response.status_code == 200 and response.json()['status'] == 'LIKE'
                assert store.tracks.item_rating(main, 'new')['status'] == 'LIKE'
                assert store.tracks.item_rating(other, 'new') is None
                pending, = store.choice_capture.file.rows(kind='recording_rating')
                assert pending['account_id'] == main
                assert pending['body']['data']['videos'] == ['new']
            else:
                assert response.status_code == 422
                result = response.json()
                assert result['outcome'] == 'rejected' and result['saved'] is True
                assert [owner['account_id'] for owner in result['owners']] == [other]
                assert not store.collection.get_saved_albums(account_id=main)
                assert [album['browse'] for album in store.collection.get_saved_albums(account_id=other)] == ['ALBUM']
        elif operation=='album':
            assert response.status_code == 200 and response.json()['outcome'] == 'confirmed'
            assert remote_main.rated==[('AUDIO','LIKE')]
            owners = store.collection.saved_album_owners('ALBUM')
            assert {owner['account_id'] for owner in owners['ALBUM']} == {other, main}
            # The shared Unsave action removes every original owner in one request.
            removed = http.post('/collection/unsave-album',data={**data,'identity_id':[main,other]})
            assert removed.status_code == 200 and removed.json()['outcome'] == 'confirmed'
            assert removed.json()['saved'] is False and removed.json()['owners'] == []
            assert remote_main.rated==[('AUDIO','LIKE'),('AUDIO','INDIFFERENT')]
            assert remote_other.rated==[('AUDIO','INDIFFERENT')]
            assert not store.collection.get_saved_albums(account_id=other)
            assert not store.collection.get_saved_albums(account_id=main)
        else:
            from tests.test_rating_capture import eventually
            eventually(lambda: remote_main.rated == [('new', 'LIKE')])
            assert store.tracks.item_rating(main, 'new')['status'] == 'LIKE'
            assert store.tracks.item_rating(other, 'new') is None


@pytest.mark.parametrize('order',['main-last','main-first','main-missing'])
def test_radio_creation_uses_the_main_account(store,monkeypatch,order):
    from yt_playlist.web import radio_session
    other = store.accounts.upsert_account('Other','brand',False)
    main = store.accounts.upsert_account('Main',None,True)
    remotes = {other:object(),main:object()}
    clients = dict(reversed(list(remotes.items()))) if order=='main-first' else dict(remotes)
    if order=='main-missing':
        clients.pop(main)
    class ConnectedBridge(Bridge):
        @property
        def connected(self):
            return True

    ctx = SimpleNamespace(store=store,client_provider=lambda:clients,now_fn=lambda:1,
                          bridge=ConnectedBridge(), local_music=None,
                          album_commands=lambda: SimpleNamespace(live=None))
    radio = radio_session.PlaylistRadio(ctx)
    monkeypatch.setattr(radio,'join',lambda *, cancelled=None:None)
    store.tracks.upsert_track('song', 'Song', 'Artist', None, 120)
    song = dict(video_id='song', title='Song', artist='Artist', duration=120,
                key=store.tracks.identity_key_for_video('song'))
    def candidates(_store, _now, *, now_source=None, initial_queue=False):
        return SimpleNamespace(by_video={'song': song}, seed_offer=lambda n: [song],
                               retain=lambda tracks: None, close=lambda: None,
                               tuning=radio_session.radio_tuning.DEFAULTS.copy())

    monkeypatch.setattr(radio_session, 'RadioCandidates', candidates)
    monkeypatch.setattr(radio.policy,'next_track',lambda session:song)
    try:
        result = radio.start()
        assert result['ok']
        created = store.playlists.get_playlist(result['playlist_id'])
        assert created is not None
        assert store.playlists.device_playlist(created.id)['entries']
    finally:
        radio.work.close_admission()
        radio.work.coordinator.call(radio.stop_workers, name='stop radio maintenance')
        radio.work.coordinator.shutdown()
        assert radio.work.wait(5)
        assert radio.work.coordinator.join(5)
