"""Shared Library rows for a recording available from local music and YouTube."""
import json
import io
from contextlib import contextmanager
from pathlib import Path
import wave
import pytest
from fastapi.testclient import TestClient

from tests.web.test_local_playback_prototype import (
    RECORDING, acoustic_matches, wait_for_identification, wait_until,
)
from yt_playlist.library import local_audio_files
from yt_playlist.composition.music_api_composition import music_api
from yt_playlist.core.music_api_contract import PlayMusic
from yt_playlist.providers import musicbrainz
from yt_playlist.web.app import create_app


def _valid_audio():
    output = io.BytesIO()
    with wave.open(output, 'wb') as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b'\0\0' * 8000)
    return output.getvalue()


def test_generated_save_counts_only_tracks_within_the_current_length_limit(store):
    tracks = []
    for video, duration in [('song', 180), ('concert', 9000)]:
        store.tracks.upsert_track(video, video, 'Artist', duration_s=duration)
        tracks.append({'recording_id': store.tracks.track_detail(video)['recording_id'], 'duration': 1})
    with TestClient(create_app(store, dict, background_work=False), base_url='http://localhost') as client:
        response = client.post('/home/generate', headers={'HX-Request': 'true'}, data={
            'name': 'A mix', 'tracks': json.dumps(tracks), 'mix_card': '1',
        })
        assert response.status_code == 200, response.text
        assert response.json()['added'] == 1
        playlist, = store.playlists.get_playlists()
        assert playlist.track_count == 1
        assert [row['recording_id'] for row in store.playlists.device_playlist(playlist.id)['entries']] == [
            tracks[0]['recording_id']]


def test_failed_canvas_save_does_not_leave_a_generated_playlist_or_recipe(store, monkeypatch):
    from yt_playlist.composition.music_api_composition import music_api
    from yt_playlist.library.recording_playlists import save_generated

    store.tracks.upsert_track('song', 'Song', 'Artist', duration_s=180)
    recording = store.tracks.track_detail('song')['recording_id']
    app = create_app(store, dict, background_work=False)

    def fail(*args, **kwargs):
        raise OSError('Controlled canvas write failure')

    monkeypatch.setattr(store.playlist_recipes, 'set_cluster_canvas', fail)
    with TestClient(app, base_url='http://localhost'):
        with pytest.raises(OSError, match='Controlled canvas write failure'):
            save_generated(store, music_api(app.state.ctx), 'A mix', [{'recording_id': recording}],
                           recipe={'model': 'cluster'}, canvas='{}', now=10)
        assert store.playlists.get_playlists() == []
        assert store.conn.execute("SELECT count(*) FROM playlist_scopes WHERE kind='app'").fetchone()[0] == 0
        assert store.conn.execute("SELECT count(*) FROM collection_file_writes "
                                  "WHERE kind IN ('playlist-recipe','playlist-canvas')").fetchone()[0] == 0


@pytest.mark.parametrize('storage', ['local', 'youtube', 'both'])
def test_first_sounds_uses_recording_playlists_and_continues_without_a_cloud_account(
        store, tmp_path, monkeypatch, storage):
    folder = tmp_path / 'music'
    folder.mkdir()
    for index in range(6):
        if storage == 'youtube' or storage == 'both' and index % 2:
            store.tracks.upsert_track(f'video-{index}', f'Song {index}', f'Artist {index}', 'Album', 180)
        else:
            (folder / f'Song {index}.mp3').write_bytes(f'audio {index}'.encode())
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda root, row, probe: {
        'title': Path(row['file']).stem, 'artist': 'Artist ' + Path(row['file']).stem.rsplit(' ', 1)[-1],
        'album': 'Album', 'duration': 180,
    })
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        if storage != 'youtube':
            assert client.post('/setup/local-music', data={'folder': str(folder)}).status_code == 200
            wait_for_identification(app)
        starter = client.get('/home/onboard/start')
        assert starter.status_code == 200, starter.text
        offered = starter.context['proto']['tracks']
        assert len(offered) == 6 and all(track['recording_id'] for track in offered)
        payload = starter.text.split("data-tracks='", 1)[1].split("'", 1)[0]
        assert json.loads(payload) == offered
        assert 'local_starter' not in starter.context
        assert 'Start First sounds' in starter.text
        saved = client.post('/home/generate', headers={'HX-Request': 'true'}, data={
            'name': 'First sounds', 'tracks': json.dumps(offered[:1]), 'first_sounds': '1', 'mix_card': '1',
        })
        assert saved.status_code == 200, saved.text
        result = saved.json()
        pid = int(result['playlist_url'].rsplit('/', 1)[-1])
        first = result['entries'][0]['occurrenceId']
        assert app.state.ctx.first_sounds.state['local_id'] == pid
        assert len(app.state.ctx.first_sounds._candidates()) == 6
        def unavailable():
            raise OSError('Controlled continuation read failure')

        with monkeypatch.context() as temporary:
            temporary.setattr(app.state.ctx.first_sounds, '_candidates', unavailable)
            playback = client.get(f'/playback/playlist/{pid}/{first}')
            assert playback.json()['entry']['recordingId'] == offered[0]['recording_id']
            assert len(store.playlists.device_playlist(pid)['entries']) == 1
        assert client.get(f'/playback/playlist/{pid}/{first}').json()['entry']['recordingId'] == offered[0]['recording_id']
        queued = store.playlists.device_playlist(pid)['entries']
        assert len(queued) == 4 and len({track['recording_id'] for track in queued}) == 4
        continuation = client.get(f'/playback/playlist/{pid}/continuation', params={'after': first}).json()['entries']
        assert [entry['occurrenceId'] for entry in continuation] == [track['id'] for track in queued[1:]]
        assert len(store.playlists.device_playlist(pid)['entries']) == 4
        tail = continuation[-1]['occurrenceId']
        remaining = client.get(f'/playback/playlist/{pid}/continuation', params={'after': tail}).json()['entries']
        assert len(remaining) == 2
        final = store.playlists.device_playlist(pid)['entries']
        assert {track['recording_id'] for track in final} == {track['recording_id'] for track in offered}
        assert all('source_policy' not in track for track in final)
        assert not store.accounts.get_accounts()
        # Having files or saved YouTube videos does not bypass the normal progression.
        home = client.get('/?panel=directions')
        assert home.context['home_default_panel'] == 'unlocks'
        assert 'radio' not in home.context['growth']['open_areas']


def test_local_profile_can_rate_a_verified_dual_source_recording_without_remote_login(
        store, tmp_path, monkeypatch):
    folder = tmp_path / 'music'
    folder.mkdir()
    (folder / 'Shared song.mp3').write_bytes(b'local audio fixture')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {
        'title': 'Shared song', 'artist': 'Shared artist', 'album': 'Shared album', 'duration': 180,
    })
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(folder)}).status_code == 200
        wait_for_identification(app)
        local, = store.tracks.local_sources.local_playback_sources()
        store.tracks.upsert_track('verified-video', 'Shared song', 'Shared artist', 'Shared album', 180)
        # Importing matching metadata associates the file with the catalog
        # recording. Rate that shared identity, not the former local-only ID.
        recording = store.tracks.recording_for_source(local['local_id'])
        assert recording == store.tracks.recording_for_source('verified-video')
        assert not store.accounts.get_accounts()
        assert store.tracks.recording_detail(recording)['rating_local_id'] == local['local_id']
        assert local['local_id'] in app.state.local_music.catalog['tracks']
        result = client.post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'})
        assert result.status_code == 200 and result.json()['ok'] is True
        assert client.get(f'/track/recording/{recording}/rating').json()['status'] == 'LIKE'
        account = store.accounts.upsert_account('Main', None, True)
        music = app.state.local_music
        with music.lock:
            music._publish(music._with_offline_folder(music.snapshot, str(folder)))
        detail = store.tracks.recording_detail(recording)
        assert detail['source_key'] == 'verified-video'
        assert detail['rating_local_id'] == local['local_id']
        result = client.post(f'/track/recording/{recording}/rating', data={'status': 'DISLIKE'})
        assert result.status_code == 200 and result.json()['ok'] is True
        assert client.get(f'/track/recording/{recording}/rating').json()['status'] == 'DISLIKE'
        assert store.tracks.repository.device_rating(local['local_id']) == 'DISLIKE'
        assert store.tracks.item_rating(account, 'verified-video') is None


@pytest.mark.parametrize('dual_source', [False, True])
def test_recording_page_and_playlist_actions_do_not_depend_on_audio_storage(
        store, tmp_path, monkeypatch, dual_source):
    folder = tmp_path / 'music'
    folder.mkdir()
    (folder / 'song.mp3').write_bytes(b'local song')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {
        'title': 'Ordinary song', 'artist': 'Ordinary artist', 'album': 'Album', 'duration': 180,
        'recording_tag': RECORDING,
    })
    acoustic_matches(store, monkeypatch, {b'local song': RECORDING})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, *, store: {
        'id': reference, 'title': 'Ordinary song', 'length': 180000,
        'artist-credit': [{'name': 'Ordinary artist'}],
    })
    if dual_source:
        store.tracks.upsert_track('cloud-copy', 'Ordinary song', 'Ordinary artist', 'Album', 180)
        recording = store.tracks.track_detail('cloud-copy')['recording_id']
        store.tracks.edit_recording_relationships('cloud-copy', 'confirm_musicbrainz_recording',
            now=10, reference=RECORDING, candidate=None, expected_recording=recording)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(folder)}).status_code == 200
        wait_for_identification(app)
        source, = store.tracks.local_sources.local_playback_sources()
        recording = source['recording_id']
        url = f'/track/recording/{recording}'
        page = client.get('/track/' + source['local_id'])
        assert page.status_code == 200 and page.url.path == url
        assert page.context['track']['recording_id'] == recording
        for control in ('Edit metadata', 'Sources and musical character', 'Listening history'):
            assert control in page.text
        assert 'Create playlist with song' not in page.text
        assert 'Local sources' not in page.text
        if dual_source:
            cloud = client.get('/track/cloud-copy')
            assert cloud.url.path == url
            assert cloud.context['track'] == page.context['track']
            assert cloud.context['ledger'] == page.context['ledger']
            assert cloud.context['rating'] == page.context['rating']
        song = {'recording_id': recording, 'title': 'Ordinary song', 'artist': 'Ordinary artist'}
        created = client.post('/songs/create-playlist', json={'name': 'Ordinary playlist', 'song': song})
        assert created.status_code == 200, created.text
        playlist_id = int(created.json()['url'].rsplit('/', 1)[-1])
        playlist = store.playlists.device_playlist(playlist_id)
        assert [item['recording_id'] for item in playlist['entries']] == [recording]
        destinations = client.get('/songs/playlists', params={'recording_id': recording}).json()
        assert any(item['id'] == playlist_id and item['already_present'] for item in destinations['playlists'])
        added = client.post('/songs/add-to-playlist', json={'song': song, 'playlist_id': playlist_id})
        assert added.status_code == 200 and 'already' in added.json()['message']
        assert len(store.playlists.device_playlist(playlist_id)['entries']) == 1
        detail = client.get(f'/playlist/{playlist_id}')
        assert detail.status_code == 200, detail.text
        assert detail.template.name == 'playlist.html'
        assert detail.context['tracks'][0]['recording_id'] == recording
        assert 'Mix with local music' not in detail.text and 'Source preference' not in detail.text
        scope = store.playlists.get_playlist(playlist_id).playlist_scope_id
        store.playlists.set_playlist_group(scope, 'Favourites')
        store.playlist_recipes.set_recipe(scope, {'model': 'cluster'}, 1)
        assert store.playlist_recipes.get_recipe(scope) == {'model': 'cluster'}
        canvas = json.dumps({'v': 1, 'nodes': [], 'trunk': []})
        cluster = client.post('/clusters/save', data={'name': 'Another playlist',
            'keep_keys': json.dumps([source['identity_key']]), 'state': canvas,
            'song_source': 'youtube', 'journey': 'shuffle'})
        assert cluster.status_code == 200 and cluster.headers.get('HX-Trigger') == 'cluster-saved', cluster.text
        generated, = [item for item in store.playlists.get_playlists() if item.id != playlist_id]
        entries = store.playlists.device_playlist(generated.id)['entries']
        assert [item['recording_id'] for item in entries] == [recording]
        assert store.playlist_recipes.get_cluster_canvas(generated.playlist_scope_id) == canvas
        artists = client.get('/artists').context['artists']
        artist, = [row for row in artists if row['artist'] == 'Ordinary artist']
        assert any(row['artist'] == 'Ordinary artist' for row in store.collection.collection_artists(playable_only=True))
        assert any(row['album'] == 'Album' for row in store.collection.collection_albums(playable_only=True))
        assert str(artist['artist_id']).isdigit()
        artist_page = client.get('/artist', params={'artist_id': artist['artist_id']})
        song, = artist_page.context['songs']
        assert song['recording_id'] == recording and 'tcPlaySong' in artist_page.text
        assert url in artist_page.text and 'Play on YouTube Music' not in artist_page.text
        search = client.get('/search/omni', params={'q': 'Ordinary'})
        assert search.status_code == 200, search.text
        assert search.text.count(f'href="{url}"') == 1
        assert 'data-playback-queue=' in search.text and '"kind": "track"' in search.text
        album, = client.get('/albums').context['albums']
        assert f'href="/album?browse={album["browse"]}"' in search.text
        assert '"kind": "album"' in search.text
        home = client.post('/home/generate', headers={'HX-Request': 'true'}, data={
            'name': 'Home playlist', 'tracks': json.dumps([{'recording_id': recording}]),
            'recipe': json.dumps({'model': 'wheelhouse'}), 'mix_card': '1', 'launch_id': 'home-save',
        })
        assert home.status_code == 200, home.text
        assert home.headers['X-Mix-Playback'] == '1'
        saved = home.json()
        assert saved['entries'][0]['recordingId'] == recording
        home_id = int(saved['playlist_url'].rsplit('/', 1)[-1])
        assert store.playlists.get_playlist(home_id).account_id is None
        assert store.playlists.device_playlist(home_id)['entries'][0]['recording_id'] == recording
        assert store.playlist_recipes.get_recipe(store.playlists.get_playlist(home_id).playlist_scope_id) == {'model': 'wheelhouse'}
        reconciled = client.post('/home/generate/reconcile', data={'launch_id': 'home-save'}).json()
        assert reconciled == saved
        index = client.get('/playlists')
        assert [row['id'] for row in index.context['rows']].count(playlist_id) == 1
        updated = client.post('/songs/metadata', json={'song': song, 'title': 'Edited song', 'genre': 'Dub'})
        assert updated.status_code == 200, updated.text
        metadata = client.get('/songs/metadata', params={'recording_id': recording}).json()['metadata']
        assert metadata['title'] == 'Edited song' and metadata['genre'] == 'Dub'
        assert 'Edited song' in client.get(url).text
        renamed = client.post(f'/playlist/{playlist_id}/rename', data={'title': 'Renamed playlist'})
        assert renamed.status_code == 200, renamed.text
        assert store.playlists.get_playlist(playlist_id).title == 'Renamed playlist'
        occurrence = playlist['entries'][0]['id']
        removed = client.post(f'/playlist/{playlist_id}/remove-track', data={'occurrence_id': occurrence})
        assert removed.status_code == 200, removed.text
        assert store.playlists.device_playlist(playlist_id)['entries'] == []
        assert 'Undo last edit' in client.get(f'/playlist/{playlist_id}').text
        copied = client.post('/playlists/copy', data={'ids': str(home_id), 'name': 'Copied playlist'})
        assert copied.status_code == 200, copied.text
        copied_playlist, = [item for item in store.playlists.get_playlists() if item.title == 'Copied playlist']
        copy_id = copied_playlist.id
        assert client.get(f'/playlist/{copy_id}').status_code == 200
        assert [item['recording_id'] for item in store.playlists.device_playlist(copy_id)['entries']] == [recording]
        copied_into = client.post('/playlists/copy-into', data={'ids': str(copy_id), 'target': str(playlist_id)})
        assert copied_into.status_code == 200, copied_into.text
        assert [item['recording_id'] for item in store.playlists.device_playlist(playlist_id)['entries']] == [recording]
        deleted = client.post('/playlists/delete', data={'ids': str(copy_id)})
        assert deleted.status_code == 200, deleted.text
        assert store.playlists.get_playlist(copy_id) is None


def test_exact_local_and_youtube_recording_has_one_artist_and_album_row(store, tmp_path, monkeypatch):
    folder = tmp_path / 'music'
    folder.mkdir()
    audio = _valid_audio()
    (folder / 'song.wav').write_bytes(audio)
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {
        'title': 'Shared song', 'artist': 'Shared artist',
        'album': 'Shared album', 'duration': 180, 'recording_tag': RECORDING,
    })
    acoustic_matches(store, monkeypatch, {audio: RECORDING})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, *, store: {
        'id': reference, 'title': 'Shared song', 'length': 180000,
        'artist-credit': [{'name': 'Shared artist'}],
        'releases': [{'id': 'B-shared', 'title': 'Shared album'}],
    })
    store.collection.add_saved_album({
        'browse': 'B-shared', 'title': 'Shared album', 'artist': 'Shared artist',
    })
    remote = store.tracks.upsert_track('remote-shared', 'Shared song', 'Shared artist',
                                       'Shared album', 180, album_browse_id='B-shared')
    recording = store.tracks.track_detail('remote-shared')['recording_id']
    store.tracks.edit_recording_relationships('remote-shared', 'confirm_musicbrainz_recording',
        now=10, reference=RECORDING, candidate=None, expected_recording=recording)
    owner = store.accounts.upsert_account('Main', None, True)
    playlist = store.playlists.upsert_playlist(owner, 'PL-shared', 'Saved music', 1, 'hash', 1.0)
    store.playlists.set_playlist_tracks(playlist, [remote])
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(folder)}).status_code == 200
        wait_until(lambda: any(row['recording_id'] == recording
                               for row in store.tracks.local_sources.local_playback_sources()))
        local_source, = store.tracks.local_sources.local_playback_sources()
        assert local_source['recording_id'] == recording
        store.history.record_history_plays(owner, 20, [local_source['identity_key']], source_timezone='UTC')
        artists = client.get('/artists')
        assert artists.status_code == 200
        artist_rows = [row for row in artists.context['artists'] if row['artist'] == 'Shared artist']
        albums = client.get('/albums')
        assert albums.status_code == 200
        album_rows = [row for row in albums.context['albums'] if row['album'] == 'Shared album']
        assert (len(artist_rows), len(album_rows)) == (1, 1), (artist_rows, album_rows)
        for row in (artist_rows[0], album_rows[0]):
            assert (row['songs'], row['plays'], row['n_pls']) == (1, 1, 1)
        assert artist_rows[0]['artist_id'] == store.artists.resolve('Shared artist')
        assert album_rows[0]['browse'] == 'B-shared'
        album_page = client.get('/album', params={'browse': 'B-shared'})
        assert album_page.status_code == 200
        assert [track['recording_id'] for track in album_page.context['table_tracks']] == [recording]
        album_id = store.collection.album_id('B-shared')
        queue = music_api(app.state.ctx).queue(PlayMusic(kind='album', id=album_id))
        assert [item['recordingId'] for item in queue] == [recording]

        # Stale source filters cannot split the ordinary collection or its links.
        for source in ('local', 'youtube'):
            artist, = client.get('/artists', params={'song_source': source}).context['artists']
            album, = client.get('/albums', params={'song_source': source}).context['albums']
            assert (artist['songs'], artist['plays'], album['songs'], album['plays']) == (1, 1, 1, 1)
            assert artist['artist_id'] == artist_rows[0]['artist_id']
            assert album['browse'] == 'B-shared'
            assert client.get('/artist', params={'artist_id': artist['artist_id']}).status_code == 200
            assert client.get('/album', params={'browse': album['browse']}).status_code == 200

        # Losing one source does not remove the recording from the collection.
        store.tracks.upsert_track('remote-shared', 'Shared song', 'Shared artist',
                                  'Shared album', 180, album_browse_id='B-shared', available=0)
        for route, label in (('/artists', 'artist'), ('/albums', 'album')):
            all_rows = client.get(route).context[route[1:]]
            local_rows = client.get(route, params={'song_source': 'local'}).context[route[1:]]
            youtube_rows = client.get(route, params={'song_source': 'youtube'}).context[route[1:]]
            assert len([row for row in all_rows if row[label] == 'Shared ' + label]) == 1
            assert len([row for row in local_rows if row[label] == 'Shared ' + label]) == 1
            assert len([row for row in youtube_rows if row[label] == 'Shared ' + label]) == 1


def test_verified_alternate_with_different_file_artist_does_not_split_all_artist(store, tmp_path, monkeypatch):
    folder = tmp_path / 'music'
    folder.mkdir()
    audio = _valid_audio()
    (folder / 'song.wav').write_bytes(audio)
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {
        'title': 'Shared song', 'artist': 'File tag artist',
        'album': 'Shared album', 'duration': 180, 'recording_tag': RECORDING,
    })
    acoustic_matches(store, monkeypatch, {audio: RECORDING})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, *, store: {
        'id': reference, 'title': 'Shared song', 'length': 180000,
        'artist-credit': [{'name': 'File tag artist'}],
        'releases': [{'id': 'B-shared', 'title': 'Shared album'}],
    })
    store.collection.add_saved_album({
        'browse': 'B-shared', 'title': 'Shared album', 'artist': 'Shared artist',
    })
    remote = store.tracks.upsert_track('remote-shared', 'Shared song', 'Shared artist',
                                       'Shared album', 180, album_browse_id='B-shared')
    recording = store.tracks.track_detail('remote-shared')['recording_id']
    store.tracks.edit_recording_relationships('remote-shared', 'confirm_musicbrainz_recording',
        now=10, reference=RECORDING, candidate=None, expected_recording=recording)
    owner = store.accounts.upsert_account('Main', None, True)
    playlist = store.playlists.upsert_playlist(owner, 'PL-shared', 'Saved music', 1, 'hash', 1.0)
    store.playlists.set_playlist_tracks(playlist, [remote])
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(folder)}).status_code == 200
        wait_for_identification(app)
        local_source, = store.tracks.local_sources.local_playback_sources()
        assert local_source['recording_id'] == recording
        local_artists = client.get('/artists', params={'song_source': 'local'}).context['artists']
        youtube_artists = client.get('/artists', params={'song_source': 'youtube'}).context['artists']
        assert [row['artist'] for row in local_artists] == ['Shared artist']
        assert [row['artist'] for row in youtube_artists] == ['Shared artist']
        all_artists = client.get('/artists').context['artists']
        all_albums = client.get('/albums').context['albums']
        assert (len(all_artists), len(all_albums)) == (1, 1), (all_artists, all_albums)
        assert all_artists[0]['songs'] == 1
