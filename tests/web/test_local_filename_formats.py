import json

from fastapi.testclient import TestClient

from yt_playlist.library import local_filename_formats as formats
from yt_playlist.library import local_audio_files
from yt_playlist.integrations.acoustid import FingerprintMatch
from yt_playlist.providers import acoustid, musicbrainz
from yt_playlist.web.app import create_app
from tests.web.test_local_playback_prototype import acoustic_matches, wait_for_identification


def test_preview_save_disable_and_reload_filename_formats(store, monkeypatch):
    app = create_app(store, dict, background_work=False)
    scheduled = []
    monkeypatch.setattr(app.state.local_music, 'schedule_identification', lambda: scheduled.append(True))
    data = {'pattern': ['{track}. {artist} :: {title}', '{title}'],
            'enabled': ['{track}. {artist} :: {title}'], 'sample': '02. Sia :: Chandelier.mp3'}
    with TestClient(app, base_url='http://localhost') as client:
        scheduled.clear()  # App startup also schedules identification.
        response = client.post('/setup/local-music/filename-formats', data={**data, 'action': 'preview'})
        assert response.status_code == 200
        assert '<td>Sia</td><td>Chandelier</td>' in response.text
        assert store.settings.get_setting(formats.SETTING) is None
        assert scheduled == []
        response = client.post('/setup/local-music/filename-formats', data={**data, 'action': 'save'})
        assert response.status_code == 200 and 'Filename formats saved.' in response.text
        assert scheduled == [True]
        expected = [{'pattern': data['pattern'][0], 'enabled': True}, {'pattern': '{title}', 'enabled': False}]
        assert formats.load(store.settings) == expected
        response = client.get('/setup/local-music')
        assert '02. Sia' not in response.text
        assert data['pattern'][0] in response.text
        assert 'Artist and title tags take precedence.' in response.text
    assert json.loads(store.settings.get_setting(formats.SETTING)) == expected


def test_invalid_format_does_not_change_saved_choices(store):
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        response = client.post('/setup/local-music/filename-formats', data={
            'pattern': ['{artist}{title}'], 'enabled': ['{artist}{title}'], 'action': 'save'})
        assert response.status_code == 200
        assert 'Use a literal filename format' in response.text
        assert 'Filename formats saved.' not in response.text
        assert store.settings.get_setting(formats.SETTING) is None


def test_version_format_preview_and_saved_setting(store):
    app = create_app(store, dict, background_work=False)
    pattern = '{artist} - {title} ({version})'
    data = {'pattern': [pattern], 'enabled': [pattern], 'sample': 'Audiofly - Atacama (Mixed).mp3'}
    with TestClient(app, base_url='http://localhost') as client:
        response = client.post('/setup/local-music/filename-formats', data={**data, 'action': 'preview'})
        assert response.status_code == 200
        assert '<th>Version</th>' in response.text
        assert '<td>Audiofly</td><td>Atacama</td><td>Mixed</td>' in response.text
        response = client.post('/setup/local-music/filename-formats', data={**data, 'action': 'save'})
        assert response.status_code == 200
        assert formats.enabled(formats.load(store.settings)) == [pattern]


def test_new_format_reconsiders_saved_candidates_without_fingerprinting_again(store, monkeypatch, tmp_path):
    (tmp_path / '02. Sia :: Chandelier.mp3').write_bytes(b'local audio')
    acoustic_matches(store, monkeypatch, {})
    store.settings.set_setting(formats.SETTING, '[]')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 216})
    calls = []
    right = '11111111-1111-4111-8111-111111111111'
    other = '22222222-2222-4222-8222-222222222222'
    def lookup(*args, **kwargs):
        calls.append(True)
        return [FingerprintMatch(reference, 'controlled', .99, duration=216) for reference in (right, other)]
    monkeypatch.setattr(acoustid, 'lookup', lookup)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Chandelier' if reference == right else 'Other song',
        'artist-credit': [{'name': 'Sia'}], 'length': 216000})
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_identification(app)
        music = app.state.local_music
        media, = music.snapshot['files']
        assert music.identity_review(media)['match'] is None
        response = client.post('/setup/local-music/filename-formats', data={
            'pattern': ['{track}. {artist} :: {title}'], 'enabled': ['{track}. {artist} :: {title}'],
            'action': 'save'})
        assert response.status_code == 200
        wait_for_identification(app)
        assert music.identity_review(media)['match']['recording_id'] == right
        assert len(calls) == 1
        client.post('/setup/local-music/filename-formats', data={'action': 'save'})
        wait_for_identification(app)
        assert music.identity_review(media)['match']['recording_id'] == right
        assert len(calls) == 1
