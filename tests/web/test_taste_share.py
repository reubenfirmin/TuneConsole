"""Guest taste shares remain portable and recipient writes stay in the recipient account."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient, seed_catalog_track
from yt_playlist.library.taste_share import GuestProfile, build_profile, decode_profile, encode_profile
from yt_playlist.web.app import create_app


def profile():
    return {'format': 'tuneconsole.taste.v2', 'created_at': 1000,
            'playlists': [{'title': 'A set', 'tracks': [
                {'key': 'one', 'video_id': 'abcdefghijk', 'title': 'First', 'artist': 'A'},
                {'key': 'two', 'video_id': 'lmnopqrstuv', 'title': 'Second', 'artist': 'B'}]}],
            'liked_songs': [{'key': 'two', 'video_id': 'lmnopqrstuv', 'title': 'Second', 'artist': 'B'}],
            'albums': [{'title': 'A release', 'artist': 'A', 'browse': 'MPREb_test', 'tracks': [
                {'video_id': 'abcdefghijk', 'title': 'First', 'artist': 'A'}]}],
            'catalog': [{'key': 'one', 'video_id': 'abcdefghijk', 'title': 'First', 'artist': 'A'},
                        {'key': 'two', 'video_id': 'lmnopqrstuv', 'title': 'Second', 'artist': 'B'}],
            'version_groups': {}, 'vibes': {},
            'groups': {'members': {}, 'allocation': {}, 'names': {}},
            'taste': {'cooccurrence': {'titles': ['A set'], 'weights': [1.0], 'centroids': [[1.0, 0.0]]},
                      'content': {'titles': [], 'weights': [], 'centroids': []},
                      'weights': {}, 'leans': {}, 'axis_multipliers': {},
                      'axis_weight_cap': 1.4, 'muted_artists': [], 'suppressed_keys': []},
            'vectors': {'cooccurrence': {'keys': ['one', 'two'], 'rows': [[1.0, 0.0], [0.0, 1.0]]},
                        'content': {'keys': [], 'rows': []},
                        'artist_cooccurrence': {'keys': [], 'rows': []},
                        'artist_content': {'keys': [], 'rows': []}},
            'content_encoder': None, 'artist_encoder': None}


def test_share_export_reads_library_catalog_and_served_vibes(store):
    seed_catalog_track(store, 'saved-song', 'Saved title', 'Saved artist', video_id='abcdefghijk')
    shared = build_profile(store, 1000)
    assert any(song['key'] == 'saved-song' for song in shared['catalog'])
    assert shared['vibes'] == {}


def test_saved_youtube_album_keeps_its_browse_id_and_ordered_tracklist(store):
    first = store.tracks.upsert_track('abcdefghijk', 'First', 'Artist', available=True)
    second = store.tracks.upsert_track('lmnopqrstuv', 'Second', 'Artist', available=True)
    store.collection.cache_album_tracklist('MPREb_shared', 'Shared album', 'Artist', None, [],
        entries=[{'entry_id': second}, {'entry_id': first}, {'entry_id': second}])
    store.collection.add_saved_album({'browse': 'MPREb_shared', 'title': 'Shared album',
                                      'artist': 'Artist'})

    shared = build_profile(store, 1000)
    album = next(row for row in shared['albums'] if row['title'] == 'Shared album')
    assert album['browse'] == 'MPREb_shared'
    assert [song['video_id'] for song in album['tracks']] == [
        'lmnopqrstuv', 'abcdefghijk', 'lmnopqrstuv']


def test_share_export_uses_confirmed_youtube_copy_for_local_playlist_entry(store, tmp_path):
    from yt_playlist.library.local_music import file_revision

    path = tmp_path / 'Shared song.mp3'
    path.write_bytes(b'local audio fixture')
    live_path = tmp_path / 'Shared song live.mp3'
    live_path.write_bytes(b'different local audio fixture')
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
        'files': {'local-song': {'root': str(tmp_path), 'file': path.name,
                                'revision': file_revision(path.stat()), 'title': 'Shared song',
                                'artist': 'Artist', 'duration': 180, 'tagged': True},
                  'local-live': {'root': str(tmp_path), 'file': live_path.name,
                                 'revision': file_revision(live_path.stat()), 'title': 'Shared song (Live)',
                                 'artist': 'Artist', 'duration': 180, 'tagged': True}}}, 1)
    local = store.conn.execute(
        "SELECT id,recording_id FROM track_sources WHERE local_id='local-song'").fetchone()
    live = store.conn.execute(
        "SELECT id,recording_id FROM track_sources WHERE local_id='local-live'").fetchone()
    store.tracks.upsert_track('abcdefghijk', 'Shared song', 'Artist', available=True)
    store.tracks.upsert_track('live-video', 'Shared song (Live)', 'Artist', available=True)
    store.tracks.associate_youtube_item('abcdefghijk', local['recording_id'],
        source='verified', evidence={'reason': 'Exact audio verified'}, now=2,
        same_recording=True)
    store.tracks.edit_recording_relationships('abcdefghijk',
        'confirm_musicbrainz_recording', now=3,
        reference='b6e98506-5896-47ba-8a99-af2dd8cebb18', candidate=None,
        expected_recording=local['recording_id'])
    playlist = store.playlists.create_device_playlist('Shared set', [
        (local['id'], local['recording_id'], None),
        (live['id'], live['recording_id'], None),
        (local['id'], local['recording_id'], None)])

    assert [entry['exact_video'] for entry in
            store.playlists.repository.mirror_state(playlist)['entries']] == ['abcdefghijk', None, 'abcdefghijk']
    shared = build_profile(store, 1000)
    exported = next(row for row in shared['playlists'] if row['title'] == 'Shared set')
    assert [song['video_id'] for song in exported['tracks']] == ['abcdefghijk', 'abcdefghijk']
    assert all(song['video_id'] != 'live-video' for song in exported['tracks'])
    assert any(song['video_id'] == 'abcdefghijk' for song in shared['catalog'])
    assert any(song['video_id'] == 'abcdefghijk' for song in GuestProfile(decode_profile(
        encode_profile(shared))).ranked())

    account = store.accounts.upsert_account('Recipient', None, True)
    recipient = FakeClient()
    app = create_app(store, lambda: {account: recipient}, now_fn=lambda: 1000, background_work=False)

    class Player:
        async def play(self, entries):
            self.entries = entries
            return {'status': 'playing'}

    player = Player()
    app.state.ctx.music_player = player
    with TestClient(app, base_url='http://127.0.0.1') as http:
        assert http.post('/share/open', files={
            'file': ('shared.tctaste', encode_profile(shared))}).status_code == 200
        collection = http.get('/share/collection', params={'source': 'playlist:0'})
        assert collection.status_code == 200 and 'Shared song' in collection.text
        assert http.post('/share/play', data={'source': 'playlist:0'}).json()['status'] == 'playing'
        assert [entry['videoId'] for entry in player.entries] == ['abcdefghijk', 'abcdefghijk']
        copied = http.post('/share/copy', data={
            'source': 'playlist:0', 'target': 'new', 'name': 'Friend copy'}).json()
        assert [song['video_id'] for song in copied['tracks']['added']] == ['abcdefghijk', 'abcdefghijk']
        assert http.post('/share/leave').status_code == 200
        assert store.playlists.get_playlist(copied['playlist_id']) is not None


def test_saved_local_album_shares_only_confirmed_tracks_for_guest_play_and_copy(store, tmp_path):
    from yt_playlist.library.local_music import file_revision

    first = tmp_path / 'First.mp3'
    second = tmp_path / 'Second.mp3'
    first.write_bytes(b'first local audio')
    second.write_bytes(b'second local audio')
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
        'files': {name: {'root': str(tmp_path), 'file': path.name,
                         'revision': file_revision(path.stat()), 'title': title,
                         'artist': 'Artist', 'album': 'Shared local album',
                         'duration': 180, 'tagged': True}
                  for name, path, title in (('first', first, 'First'), ('second', second, 'Second'))}}, 1)
    recording = store.conn.execute(
        "SELECT recording_id FROM track_sources WHERE local_id='first'").fetchone()['recording_id']
    store.tracks.upsert_track('abcdefghijk', 'First', 'Artist', available=True)
    store.tracks.associate_youtube_item('abcdefghijk', recording, source='verified',
        evidence={'reason': 'Exact audio verified'}, now=2, same_recording=True)
    store.tracks.edit_recording_relationships('abcdefghijk',
        'confirm_musicbrainz_recording', now=3,
        reference='b6e98506-5896-47ba-8a99-af2dd8cebb18', candidate=None,
        expected_recording=recording)
    local_album = store.conn.execute(
        "SELECT provider_id FROM album_provider_ids WHERE provider='local'").fetchone()
    assert store.collection.set_local_album_saved(local_album['provider_id'], True, now=4)

    shared = build_profile(store, 1000)
    album = next(row for row in shared['albums'] if row['title'] == 'Shared local album')
    assert album['browse'] is None
    assert [song['video_id'] for song in album['tracks']] == ['abcdefghijk']
    assert any(song['video_id'] == 'abcdefghijk' for song in shared['catalog'])

    account = store.accounts.upsert_account('Recipient', None, True)
    app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 1000,
                     background_work=False)

    class Player:
        async def play(self, entries):
            self.entries = entries
            return {'status': 'playing'}

    player = Player()
    app.state.ctx.music_player = player
    with TestClient(app, base_url='http://127.0.0.1') as http:
        assert http.post('/share/open', files={
            'file': ('album.tctaste', encode_profile(shared))}).status_code == 200
        assert 'data-save-album' not in http.get('/share').text
        collection = http.get('/share/collection', params={'source': 'album:0'})
        assert collection.status_code == 200 and 'First' in collection.text
        assert 'Second' not in collection.text
        assert http.post('/share/play', data={'source': 'album:0'}).json()['status'] == 'playing'
        assert [entry['videoId'] for entry in player.entries] == ['abcdefghijk']
        copied = http.post('/share/copy', data={
            'source': 'album:0', 'target': 'new', 'name': 'Local album copy'}).json()
        assert [song['video_id'] for song in copied['tracks']['added']] == ['abcdefghijk']


def test_roundtrip_ranks_sender_music_without_recipient_store():
    original = profile()
    loaded = decode_profile(encode_profile(original))
    guest = GuestProfile(loaded)
    assert [song['video_id'] for song in guest.ranked()] == ['abcdefghijk', 'lmnopqrstuv']
    loaded['taste']['suppressed_keys'] = ['one']
    assert [song['video_id'] for song in guest.ranked()] == ['lmnopqrstuv']


@pytest.mark.parametrize(('field', 'value'), [
    ('version_groups', {'one': 17}),
    ('muted_artists', [None]),
    ('vibes', {'one': {'relax': 'high'}}),
    ('artist_ids', 17),
    ('vector_rows', [[1.0], [1.0, 0.0]]),
])
def test_invalid_guest_evidence_cannot_replace_a_usable_profile(store, field, value):
    document = profile()
    invalid = deepcopy(document)
    if field == 'version_groups':
        invalid['version_groups'] = value
    elif field == 'muted_artists':
        invalid['taste']['muted_artists'] = value
    elif field == 'vibes':
        invalid['vibes'] = value
    elif field == 'artist_ids':
        invalid['catalog'][0]['artist_ids'] = value
    else:
        invalid['vectors']['cooccurrence']['rows'] = value

    with pytest.raises(ValueError):
        decode_profile(encode_profile(invalid))
    app = create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as http:
        assert http.post('/share/open', files={
            'file': ('valid.tctaste', encode_profile(document))}).status_code == 200
        active = app.state.ctx.guest_profile
        assert active.ranked() and active.radio_rows()
        rejected = http.post('/share/open', files={
            'file': ('invalid.tctaste', encode_profile(invalid))})
        assert rejected.status_code == 200
        assert app.state.ctx.guest_profile is active
        assert active.ranked() and active.radio_rows()


def test_guest_ranking_uses_current_groups_and_selected_vibe():
    shared = profile()
    shared['vectors']['cooccurrence']['rows'] = [[1.0, 0.0], [1.0, 0.0]]
    shared['groups'] = {'members': {'one': 'quiet', 'two': 'favored'},
                        'allocation': {'quiet': .05, 'favored': .95},
                        'names': {'quiet': 'Quiet', 'favored': 'Favored'}}
    guest = GuestProfile(decode_profile(encode_profile(shared)))
    assert [song['key'] for song in guest.ranked()] == ['two', 'one']
    shared['groups'] = {'members': {}, 'allocation': {}, 'names': {}}
    shared['vibes'] = {'one': {'relax': .1}, 'two': {'relax': .9}}
    guest = GuestProfile(decode_profile(encode_profile(shared)), vibe='relax')
    assert [song['key'] for song in guest.ranked()] == ['two', 'one']


def test_guest_on_air_continues_after_each_occurrence_and_rejects_old_session(store):
    shared = profile()
    shared['catalog'] = [
        {'key': f'guest-{index}', 'video_id': f'{index:011d}',
         'title': f'Guest song {index}', 'artist': f'Artist {index}'}
        for index in range(20)]
    shared['vectors']['cooccurrence'] = {
        'keys': [song['key'] for song in shared['catalog']],
        'rows': [[1 - index / 40, index / 40] for index in range(20)]}
    app = create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    class Player:
        async def play(self, entries):
            self.entries = entries
            return {'status': 'playing'}
    player = Player()
    app.state.ctx.music_player = player
    with TestClient(app, base_url='http://127.0.0.1') as http:
        assert http.post('/share/open', files={'file': ('friend.tctaste', encode_profile(shared))}).status_code == 200
        assert http.post('/share/play', data={'source': 'on_air'}).json()['status'] == 'playing'
        assert len(player.entries) == 12
        first = player.entries[0]
        assert 'occurrenceId' not in first
        session = first['guestRadio']['session']
        continued = http.post('/share/continue', json={
            'session': session, 'occurrence': first['guestRadio']['occurrence']})
        assert continued.status_code == 200
        following = continued.json()['entries']
        assert len(following) == 12
        assert all('occurrenceId' not in entry for entry in following)
        assert first['videoId'] not in [entry['videoId'] for entry in following]
        assert any(entry['guestRadio']['occurrence'] == '13' for entry in following)
        assert http.post('/share/focus', data={'interest': 'A set'}).status_code == 200
        assert http.post('/share/continue', json={
            'session': session, 'occurrence': following[0]['guestRadio']['occurrence']}).status_code == 200
        assert http.post('/share/open', files={'file': ('friend.tctaste', encode_profile(shared))}).status_code == 200
        assert http.post('/share/continue', json={
            'session': session, 'occurrence': following[1]['guestRadio']['occurrence']}).status_code == 409


@pytest.mark.parametrize(('route', 'field', 'value'), [
    ('/share/focus', 'interest', 'A set'),
    ('/share/vibe', 'vibe', 'relax'),
])
def test_guest_on_air_steering_keeps_current_playback_continuable(store, route, field, value):
    shared = profile()
    shared['catalog'] = [
        {'key': f'guest-{index}', 'video_id': f'{index:011d}',
         'title': f'Guest song {index}', 'artist': f'Artist {index}'}
        for index in range(20)]
    if field == 'interest':
        shared['taste']['cooccurrence'] = {
            'titles': ['A set', 'Other set'], 'weights': [.9, .1],
            'centroids': [[1., 0.], [0., 1.]]}
        shared['vectors']['cooccurrence'] = {
            'keys': [song['key'] for song in shared['catalog']],
            'rows': [[1., 0.] if index < 10 else [0., 1.] for index in range(20)]}
        value = 'Other set'
    else:
        shared['vectors']['cooccurrence'] = {
            'keys': [song['key'] for song in shared['catalog']],
            'rows': [[1., 0.] for _ in range(20)]}
        shared['vibes'] = {song['key']: {'relax': float(index == 19)}
                           for index, song in enumerate(shared['catalog']) if index}
    app = create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as http:
        assert http.post('/share/open', files={'file': ('friend.tctaste', encode_profile(shared))}).status_code == 200
        guest = app.state.ctx.guest_profile
        original = guest.radio_entries()
        first = original[0]['guest_radio']
        assert http.post(route, data={field: value}).status_code == 200
        steered = guest.radio_entries()
        assert steered[0]['guest_radio'] == first
        assert steered[0]['key'] == original[0]['key']
        assert [row['key'] for row in steered[1:]] != [row['key'] for row in original[1:]]
        assert steered[1]['key'] == ('guest-10' if field == 'interest' else 'guest-19')
        continued = http.post('/share/continue', json={
            'session': first['session'], 'occurrence': first['occurrence']})
        assert continued.status_code == 200, continued.text
        following = continued.json()['entries']
        assert following[0]['videoId'] == steered[1]['video_id']
        assert following[0]['guestRadio']['session'] == first['session']
        assert http.post('/share/continue', json={
            'session': first['session'],
            'occurrence': following[0]['guestRadio']['occurrence']}).status_code == 200


def test_guest_on_air_keeps_playing_after_the_catalog_has_been_queued():
    guest = GuestProfile(profile())
    session = guest.radio_session
    occurrences = []
    for _ in range(25):
        current = guest.radio_entries()
        assert current
        occurrences.append(current[0]['guest_radio']['occurrence'])
        assert guest.advance_radio(session, occurrences[-1])
    assert len(set(occurrences)) == 25


def test_guest_next_set_keeps_the_current_song_continuable():
    shared = profile()
    shared['catalog'] = [
        {'key': f'guest-{index}', 'video_id': f'{index:011d}',
         'title': f'Guest song {index}', 'artist': f'Artist {index}'}
        for index in range(20)]
    guest = GuestProfile(shared)
    original = guest.radio_entries()
    guest.next_radio_set()
    refreshed = guest.radio_entries()
    assert refreshed[0]['guest_radio'] == original[0]['guest_radio']
    assert [row['key'] for row in refreshed[1:]] != [row['key'] for row in original[1:]]
    assert guest.advance_radio(**original[0]['guest_radio']) is not None


def test_guest_open_copy_private_switch_back(store):
    account = store.accounts.upsert_account('mine', None, True)

    class Recipient(FakeClient):
        def create_playlist(self, title, description, **options):
            self.privacy = options.get('privacy_status', 'PRIVATE')
            return super().create_playlist(title, description)

        def rate_playlist(self, playlist_id, rating):
            self.saved_album_rating = playlist_id, rating
            return {'status': 'STATUS_SUCCEEDED'}

    recipient = Recipient(albums={'MPREb_test': {'title': 'A release', 'audioPlaylistId': 'OLAK5_test',
                                                'artists': [{'name': 'A'}]}},
                          catalog={video: {'videoId': video, 'title': title, 'artists': [{'name': artist}]}
                                   for video, title, artist in [('abcdefghijk', 'First', 'A'),
                                                                ('lmnopqrstuv', 'Second', 'B')]})
    app = create_app(store, lambda: {account: recipient}, now_fn=lambda: 1000, background_work=False)
    class Player:
        async def play(self, entries):
            self.entries = entries
            return {'status': 'playing'}
    player = Player()
    app.state.ctx.music_player = player
    with TestClient(app, base_url='http://127.0.0.1') as http:
        response = http.post('/share/open', files={'file': ('friend.tctaste', encode_profile(profile()))})
        assert response.status_code == 200
        assert 'Find a collection' in response.text
        assert 'Guest music' in response.text
        assert 'First' in response.text
        assert 'Find a collection' in http.get('/', headers={'accept': 'text/html'}).text
        copied = http.post('/share/copy', data={'source': 'playlist:0', 'target': 'new', 'name': 'From a friend'})
        assert copied.status_code == 200, copied.text
        assert copied.json()['added'] == 2
        assert copied.json()['destination']['title'] == 'From a friend'
        assert copied.json()['tracks']['added'] == [
            {'video_id': 'abcdefghijk', 'title': 'First', 'artist': 'A'},
            {'video_id': 'lmnopqrstuv', 'title': 'Second', 'artist': 'B'}]
        assert store.playlists.reconcile_mirror(copied.json()['playlist_id'], {account: recipient}) in (
            'confirmed', 'pending_update')
        assert recipient.privacy == 'PRIVATE'
        assert recipient.added[-1][1] == ['abcdefghijk', 'lmnopqrstuv']
        played = http.post('/share/play', data={'source': 'playlist:0'})
        assert played.json()['status'] == 'playing'
        assert [entry['videoId'] for entry in player.entries] == ['abcdefghijk', 'lmnopqrstuv']
        assert http.post('/share/play', data={'video_id': 'not-in-share'}).status_code == 422
        already = http.post('/share/copy', data={'source': 'liked', 'target': str(copied.json()['playlist_id'])})
        assert already.json()['status'] == 'already_present'
        assert already.json()['already_present'] == 1
        assert already.json()['destination'] == {'id': copied.json()['playlist_id'], 'title': 'From a friend'}
        assert already.json()['tracks']['already_present'] == [
            {'video_id': 'lmnopqrstuv', 'title': 'Second', 'artist': 'B'}]
        saved_album = http.post('/share/save-album', data={'browse': 'MPREb_test'})
        assert saved_album.json()['status'] == 'saved'
        assert recipient.saved_album_rating == ('OLAK5_test', 'LIKE')
        assert http.post('/share/save-album', data={'browse': 'MPREb_test'}).json()['status'] == 'already_present'
        liked = http.post('/share/like', data={'video_id': 'abcdefghijk'})
        assert liked.json()['status'] == 'saved'
        assert ('abcdefghijk', 'LIKE') in recipient.rated
        from yt_playlist.composition import playback_feedback
        import time
        deadline = time.monotonic() + 5
        while store.playback_feedback.pending() and time.monotonic() < deadline:
            if not playback_feedback.drain(store):
                time.sleep(0.01)
        assert http.post('/share/like', data={'video_id': 'abcdefghijk'}).json()['status'] == 'already_present'
        assert http.post('/share/leave').status_code == 200
        assert 'Share your collection' in http.get('/share').text
        assert 'Find a collection' not in http.get('/', headers={'accept': 'text/html'}).text
        saved = store.playlists.get_playlist(copied.json()['playlist_id'])
        assert saved is not None
        assert [row[1] for row in store.playlists.get_playlist_tracks_with_meta(saved.id)] == [
            'abcdefghijk', 'lmnopqrstuv']


def test_guest_copy_saves_locally_while_disconnected_and_mirrors_once_on_return(store):
    account = store.accounts.upsert_account('mine', None, True)
    clients = {}
    app = create_app(store, lambda: clients, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as http:
        assert http.post('/share/open', files={
            'file': ('friend.tctaste', encode_profile(profile()))}).status_code == 200
        before = store.conn.execute('SELECT count(*) FROM playlists').fetchone()[0]
        copied = http.post('/share/copy', data={
            'source': 'playlist:0', 'target': 'new', 'name': 'From offline guest'})
        assert copied.status_code == 200, copied.text
        playlist_id = copied.json()['playlist_id']
        assert copied.json()['added'] == 2
        saved = store.playlists.get_playlist(playlist_id)
        assert saved.account_id == account and saved.provider_playlist_id is None
        assert [row[1] for row in store.playlists.get_playlist_tracks_with_meta(playlist_id)] == [
            'abcdefghijk', 'lmnopqrstuv']
        assert store.conn.execute('SELECT count(*) FROM playlists').fetchone()[0] == before + 1
        assert store.playlists.reconcile_mirror(playlist_id, clients) == 'waiting_for_account'

        assert http.post('/share/leave').status_code == 200
        personal = http.get(f'/playlist/{playlist_id}')
        assert personal.status_code == 200
        assert 'From offline guest' in personal.text
        assert 'First' in personal.text and 'Second' in personal.text

        recipient = FakeClient(catalog={
            video: {'videoId': video, 'title': title, 'artists': [{'name': artist}]}
            for video, title, artist in [('abcdefghijk', 'First', 'A'),
                                         ('lmnopqrstuv', 'Second', 'B')]})
        clients[account] = recipient
        assert store.playlists.reconcile_mirror(playlist_id, clients) in ('confirmed', 'pending_update')
        mirror = store.playlists.get_playlist(playlist_id).provider_playlist_id
        assert mirror and len(recipient.created) == 1
        assert recipient.added[-1][1] == ['abcdefghijk', 'lmnopqrstuv']
        assert store.playlists.reconcile_mirror(playlist_id, clients) in ('confirmed', 'pending_update')
        assert store.playlists.get_playlist(playlist_id).provider_playlist_id == mirror
        assert len(recipient.created) == 1
        assert store.conn.execute('SELECT count(*) FROM playlists').fetchone()[0] == before + 1


def test_guest_collections_load_only_when_opened_and_page_songs(store):
    shared = profile()
    shared['playlists'][0]['tracks'] = [
        {'key': f'song-{index}', 'video_id': f'{index:011d}', 'title': f'Private row {index}', 'artist': 'Friend'}
        for index in range(205)]
    app = create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as http:
        assert http.post('/share/open', files={'file': ('friend.tctaste', encode_profile(shared))}).status_code == 200
        page = http.get('/share').text
        assert '205 songs' in page
        assert 'Private row 0' not in page
        first = http.get('/share/collection', params={'source': 'playlist:0'}).text
        assert 'Private row 0' in first and 'Private row 99' in first
        assert 'Private row 100' not in first and 'data-collection-more="2"' in first
        last = http.get('/share/collection', params={'source': 'playlist:0', 'page': 3}).text
        assert 'Private row 200' in last and 'Private row 204' in last
        assert 'data-collection-more' not in last



@pytest.mark.parametrize(('source', 'selected', 'expected'), [
    ('selection', ['lmnopqrstuv', 'abcdefghijk'], ['lmnopqrstuv', 'abcdefghijk']),
    ('playlist:0', [], ['abcdefghijk', 'lmnopqrstuv', 'abcdefghijk']),
])
def test_guest_copy_preserves_displayed_selection_order_and_playlist_repeats(
        store, source, selected, expected):
    account = store.accounts.upsert_account('mine', None, True)

    class Recipient(FakeClient):
        def create_playlist(self, title, description, **options):
            return super().create_playlist(title, description)

    recipient = Recipient(catalog={
        'abcdefghijk': {'videoId': 'abcdefghijk', 'title': 'First', 'artists': [{'name': 'A'}]},
        'lmnopqrstuv': {'videoId': 'lmnopqrstuv', 'title': 'Second', 'artists': [{'name': 'B'}]},
    })
    shared = profile()
    shared['taste']['cooccurrence']['centroids'] = [[0.0, 1.0]]
    shared['playlists'][0]['tracks'].append(shared['playlists'][0]['tracks'][0])
    app = create_app(store, lambda: {account: recipient}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as http:
        assert http.post('/share/open', files={'file': ('friend.tctaste', encode_profile(shared))}).status_code == 200
        assert [song['video_id'] for song in app.state.ctx.guest_profile.ranked()] == [
            'lmnopqrstuv', 'abcdefghijk']
        copied = http.post('/share/copy', data={
            'source': source, 'selected': selected, 'target': 'new', 'name': 'From a friend'})
        assert copied.status_code == 200, copied.text
        assert [song['video_id'] for song in copied.json()['tracks']['added']] == expected
        pid = copied.json()['playlist_id']
        for _ in range(3):
            if store.playlists.reconcile_mirror(pid, {account: recipient}) == 'confirmed':
                break
        playlist = store.playlists.get_playlist(pid)
        assert playlist is not None
        assert [t['videoId'] for t in recipient.get_playlist(playlist.provider_playlist_id)['tracks']] == expected
        assert [row[1] for row in store.playlists.get_playlist_tracks_with_meta(playlist.id)] == expected


def test_guest_copy_result_names_added_and_already_present_songs_in_order(store):
    account = store.accounts.upsert_account('mine', None, True)
    app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as http:
        assert http.post('/share/open', files={
            'file': ('friend.tctaste', encode_profile(profile()))}).status_code == 200
        first = http.post('/share/copy', data={'source': 'selection', 'selected': ['abcdefghijk'],
                                               'target': 'new', 'name': 'Saved songs'}).json()
        result = http.post('/share/copy', data={
            'source': 'playlist:0', 'target': str(first['playlist_id'])}).json()
        assert result['destination'] == {'id': first['playlist_id'], 'title': 'Saved songs'}
        assert result['tracks'] == {
            'added': [{'video_id': 'lmnopqrstuv', 'title': 'Second', 'artist': 'B'}],
            'already_present': [{'video_id': 'abcdefghijk', 'title': 'First', 'artist': 'A'}],
            'unavailable': []}
        assert (result['added'], result['already_present'], result['unavailable']) == (1, 1, 0)


def test_guest_copy_identifies_recipient_unavailable_songs(store):
    seed_catalog_track(store, 'recipient-first', 'First', 'A',
                       video_id='abcdefghijk', available=1)
    seed_catalog_track(store, 'recipient-second', 'Second', 'B',
                       video_id='lmnopqrstuv', available=0)
    account = store.accounts.upsert_account('mine', None, True)
    app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as http:
        assert http.post('/share/open', files={
            'file': ('friend.tctaste', encode_profile(profile()))}).status_code == 200
        first = http.post('/share/copy', data={
            'source': 'playlist:0', 'target': 'new', 'name': 'Saved songs'}).json()
        assert first['tracks'] == {
            'added': [{'video_id': 'abcdefghijk', 'title': 'First', 'artist': 'A'}],
            'already_present': [],
            'unavailable': [{'video_id': 'lmnopqrstuv', 'title': 'Second', 'artist': 'B'}]}
        playlist = store.playlists.get_playlist(first['playlist_id'])
        assert [row[1] for row in store.playlists.get_playlist_tracks_with_meta(playlist.id)] == [
            'abcdefghijk']
        repeated = http.post('/share/copy', data={
            'source': 'playlist:0', 'target': str(playlist.id)}).json()
        assert repeated['tracks'] == {
            'added': [],
            'already_present': [{'video_id': 'abcdefghijk', 'title': 'First', 'artist': 'A'}],
            'unavailable': [{'video_id': 'lmnopqrstuv', 'title': 'Second', 'artist': 'B'}]}


def test_text_share_import_and_invalid_links(store):
    app = create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as http:
        opened = http.post('/share/open', data={'kind': 'album'}, files={
            'file': ('A release.txt', b'# TuneConsole album: MPREb_test\n'
                     b'https://music.youtube.com/watch?v=abcdefghijk\n')})
        assert 'A release' in opened.text
        assert 'Save album to my Collection' in opened.text
        assert [song['video_id'] for song in app.state.ctx.guest_profile.ranked()] == ['abcdefghijk']
        assert [song['video_id'] for song in app.state.ctx.guest_profile.radio_rows()] == ['abcdefghijk']
        invalid = http.post('/share/open', data={'kind': 'playlist'}, files={
            'file': ('bad.txt', b'https://example.com/watch?v=abcdefghijk\n')})
        assert 'unsupported link' in invalid.text


@pytest.mark.parametrize(('kind', 'contents'), [
    ('playlist', b'https://music.youtube.com/watch?v=abcdefghijk\n'),
    ('album', b'# TuneConsole album: MPREb_test\n'
              b'https://music.youtube.com/watch?v=abcdefghijk\n'),
])
def test_text_share_import_shows_song_identity_to_recipient(store, kind, contents):
    account = store.accounts.upsert_account('mine', None, True)
    recipient = FakeClient(catalog={
        'abcdefghijk': {'videoId': 'abcdefghijk', 'title': 'First',
                        'artists': [{'name': 'A'}]}})
    app = create_app(store, lambda: {account: recipient}, now_fn=lambda: 1000,
                     background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as http:
        opened = http.post('/share/open', data={'kind': kind}, files={
            'file': ('A release.txt', contents)})
        assert opened.status_code == 200
        assert 'First' in opened.text


def test_text_share_import_keeps_repeats_and_labels_unresolved_songs(store):
    account = store.accounts.upsert_account('mine', None, True)

    class Recipient(FakeClient):
        def __init__(self):
            super().__init__(catalog={
                'abcdefghijk': {'videoId': 'abcdefghijk', 'title': 'First',
                                'artists': [{'name': 'A'}]}})
            self.lookups = []

        def get_song(self, videoId):
            self.lookups.append(videoId)
            return super().get_song(videoId)

    recipient = Recipient()
    app = create_app(store, lambda: {account: recipient}, now_fn=lambda: 1000,
                     background_work=False)
    contents = (b'https://music.youtube.com/watch?v=abcdefghijk\n'
                b'https://music.youtube.com/watch?v=lmnopqrstuv\n'
                b'https://music.youtube.com/watch?v=abcdefghijk\n')
    with TestClient(app, base_url='http://127.0.0.1') as http:
        opened = http.post('/share/open', data={'kind': 'playlist'}, files={
            'file': ('A set.txt', contents)})
        assert opened.status_code == 200
        tracks = app.state.ctx.guest_profile.document['playlists'][0]['tracks']
        assert [(row['video_id'], row['title'], row['artist']) for row in tracks] == [
            ('abcdefghijk', 'First', 'A'),
            ('lmnopqrstuv', 'Unknown track', ''),
            ('abcdefghijk', 'First', 'A')]
        assert recipient.lookups == ['abcdefghijk', 'lmnopqrstuv']
        collection = http.get('/share/collection', params={'source': 'playlist:0'}).text
        assert collection.count('<span class="taste-share-song-title">First ') == 2
        assert collection.count('aria-label="Play First"') == 2
        assert 'Unknown track' in collection
        assert '>lmnopqrstuv <' not in collection


def test_guest_play_reaches_recipient_player_and_waits_for_confirmation(store):
    app = create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as http:
        http.post('/share/open', files={'file': ('friend.tctaste', encode_profile(profile()))})
        with http.websocket_connect('/api/music/player', headers={'host': '127.0.0.1'}) as socket, ThreadPoolExecutor() as pool:
            pending = pool.submit(http.post, '/share/play', data={'source': 'playlist:0'})
            command = socket.receive_json()
            assert [entry['videoId'] for entry in command['entries']] == [
                'abcdefghijk', 'lmnopqrstuv']
            assert not pending.done()
            socket.send_json({'id': command['id'], 'status': 'playing',
                              'video_id': 'abcdefghijk'})
            assert pending.result(timeout=5).json()['status'] == 'playing'
