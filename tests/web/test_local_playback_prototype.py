import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import Event
from time import monotonic, sleep
from urllib.parse import parse_qs
import wave

import pytest
from fastapi.testclient import TestClient
from yt_playlist.web.app import create_app
from yt_playlist.integrations.acoustid import AcoustIDIAO, FingerprintMatch
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library import listening_evidence, local_identification, local_audio_files, local_music
from yt_playlist.core.migrations import local_source_cutover
from yt_playlist.core.migrations.runner import Context
from yt_playlist.providers import acoustid, musicbrainz
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


RECORDING = 'b6e98506-5896-47ba-8a99-af2dd8cebb18'
OTHER_RECORDING = '85ba567f-e8a7-47ca-9e9d-891c63240693'
WORK = 'c07a2379-900e-4c51-a84d-517f752bf6da'


def retry_scheduled(music):
    """Identification retries are a named job on the worker coordinator."""
    with music.work.coordinator._condition:
        return ('local recording retry' in music.work.coordinator._turns
                or 'local recording retry' in music.work.coordinator._running)


def wait_until(ready):
    deadline = monotonic() + 10
    while not ready() and monotonic() < deadline:
        sleep(.01)
    assert ready()


def wait_for_scan(app):
    wait_until(lambda: app.state.local_music.progress is None)


def wait_for_identification(app):
    music = app.state.local_music

    def finished():
        with music.lock:
            if (retry_scheduled(music)
                    or music._identification_active
                    or music.identification_progress is not None
                    or music.progress is not None):
                return False
        now = music.now()
        return not any(deadline is not None and deadline <= now
                       for _, _, deadline in music._pending_identification())

    wait_until(finished)


def acoustic_matches(store, monkeypatch, by_audio):
    store.settings.set_setting(acoustid.KEY, 'fixture')
    # This fixture supplies fingerprint identities only. Metadata fallback has
    # its own provider fixtures; an intentional miss must not use the network.
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *args, **kwargs: [])
    monkeypatch.setattr(local_identification, 'fingerprint', lambda audio, _: audio.read())
    monkeypatch.setattr(acoustid, 'lookup', lambda content, duration, **_: [
        FingerprintMatch(by_audio[content], WORK, .99, duration=duration),
    ] if content in by_audio else [])


def test_clusters_playback_tries_verified_video_when_preferred_local_file_disappears(store, tmp_path, monkeypatch):
    audio = tmp_path / 'dual.mp3'
    audio.write_bytes(b'dual recording')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Dual', 'length': 180000, 'artist-credit': [{'name': 'Artist'}],
    })
    acoustic_matches(store, monkeypatch, {b'dual recording': RECORDING})
    store.tracks.upsert_track('verified-video', 'Dual', 'Artist', '', 180, 1)
    recording = store.tracks.track_detail('verified-video')['recording_id']
    store.tracks.edit_recording_relationships('verified-video', 'confirm_musicbrainz_recording',
        now=10, reference=RECORDING, candidate=None, expected_recording=recording)
    app = create_app(store, dict, background_work=False)

    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(tmp_path)}).status_code == 200
        wait_for_identification(app)
        media_id, = app.state.local_music.snapshot['files']
        local_source, = store.tracks.local_sources.local_playback_sources()
        assert local_source['recording_id'] == recording
        store.conn.execute('UPDATE track_sources SET playback_preferred=1 WHERE id=?', (local_source['id'],))
        store.conn.commit()
        key = store.tracks.track_detail('verified-video')['identity_key']
        params = {'key': key}
        assert client.get('/clusters/playback', params=params).json()['entry']['localId'] == media_id

        # The scan has not yet noticed the missing file, so its preferred row
        # still leads the query. Dispatch must try the verified video next.
        audio.unlink()
        assert app.state.local_music.catalog['tracks'][media_id]['available']
        fallback = client.get('/clusters/playback', params=params)
        assert fallback.status_code == 200
        assert fallback.json()['entry']['videoId'] == 'verified-video'


def install_old_local_registry(store, snapshot):
    """Recreate the old registry shape and exercise the cutover transaction."""
    from tests.test_local_source_storage import _restore_local_album_guards
    _restore_local_album_guards(store)
    for name in (*local_source_cutover.source_locators.GUARDS,
                 *local_source_cutover.source_locators.ALBUM_GUARDS):
        sql = store.conn.execute("SELECT sql FROM sqlite_schema WHERE name=?", (name,)).fetchone()[0]
        store.conn.execute(f'DROP TRIGGER {name}')
        store.conn.execute(local_source_cutover.predecessor_trigger(sql, name))
    store.conn.commit()
    store.settings.set_setting(local_source_cutover.REGISTRY_KEY, json.dumps(snapshot))
    store.settings.set_setting('local_music', None)
    store.conn.execute('BEGIN IMMEDIATE')
    local_source_cutover.install(store.conn, Context(14))
    local_source_cutover.validate(store.conn)
    from yt_playlist.core.migrations import local_state_files
    local_state_files.install(store.conn, None)
    for name in local_source_cutover.source_locators.ALBUM_GUARDS:
        store.conn.execute(f'DROP TRIGGER {name}')
    from yt_playlist.core.migrations import enrichment_results_and_musical_sources_cutover, local_source_files
    local_source_files.install(store.conn, None)
    enrichment_results_and_musical_sources_cutover._migrate_artwork_releases(store.conn)
    store.conn.commit()
    store.init_schema()


def test_home_does_not_request_an_extra_mix_for_registered_local_music(store, tmp_path, monkeypatch):
    from yt_playlist.rec import account_growth

    folder = tmp_path / 'music'
    folder.mkdir()
    store.onboarding_progress.record(1, unlocked=('listening',))
    account = store.accounts.upsert_account('Main', None, True)
    remote = store.tracks.upsert_track('remote', 'YouTube recording', 'Artist', '', 180, 1)
    playlist = store.playlists.upsert_playlist(account, 'PL-base', 'Existing playlist', 1, 'fixture', 1)
    store.playlists.set_playlist_tracks(playlist, [remote])
    app = create_app(store, dict, background_work=False)

    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(folder)}).status_code == 200
        wait_for_scan(app)
        assert app.state.local_music.has_folders()
        for params in ({}, {'fragment': 'true'}, {'song_source': 'all'}):
            page = client.get('/', params={'panel': 'directions', **params})
            assert page.status_code == 200
            if params.get('fragment'):
                # The full page loads its panels when they open; the fragment is the panel.
                assert 'id="home-mixes-title"' in page.text
            assert 'Library mix' not in page.text
            assert 'home-library-mix' not in page.text
            assert '/home/library-mix' not in page.text
        assert client.get('/home/library-mix').status_code == 404


def test_ordinary_playlist_availability_and_edits(store, tmp_path, monkeypatch):
    (tmp_path / 'dual.mp3').write_bytes(b'dual')
    (tmp_path / 'local.mp3').write_bytes(b'local')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    # These fixture bytes are not an MP3. Supply their decoded-audio identity so
    # renaming the file exercises source recovery without depending on ffmpeg
    # accepting invalid audio.
    monkeypatch.setattr(local_audio_files, 'audio_digest', lambda root, row, _: (root / row['file']).read_bytes().hex())
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda ref, **_: {
        'id': ref, 'title': 'Dual' if ref == RECORDING else 'Local only',
        'length': 180000, 'artist-credit': [{'name': 'Artist'}],
    })
    acoustic_matches(store, monkeypatch, {b'dual': RECORDING, b'local': OTHER_RECORDING})
    account = store.accounts.upsert_account('Main', None, True)
    dual = store.tracks.upsert_track('remote-exact', 'Dual video', 'Artist', '', 180, 1)
    remote = store.tracks.upsert_track('remote-only', 'YouTube only', 'Artist', '', 180, 1)
    recording = store.tracks.track_detail('remote-exact')['recording_id']
    store.tracks.edit_recording_relationships('remote-exact', 'confirm_musicbrainz_recording',
        now=10, reference=RECORDING, candidate=None,
        expected_recording=recording)
    source = store.playlists.upsert_playlist(account, 'PL-mixed-base', 'Existing playlist', 2, 'hash', 1.0)
    store.playlists.set_playlist_tracks(source, [dual, remote])

    app = create_app(store, dict, background_work=False)
    repo = store.playlists.repository

    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_scan(app)
        wait_for_identification(app)
        for row in store.tracks.local_sources.local_playback_sources():
            store.tracks.set_track_genre(row['id'], 'Techno')
        files = {row['identity_key']: row for row in store.tracks.local_sources.local_playback_sources()}
        dual_file = next(row for row in files.values() if row['recording_id'] == recording)
        local_file = next(row for row in files.values() if row['recording_id'] != recording)
        dual_key = store.tracks.track_detail('remote-exact')['identity_key']
        cluster_play = '/clusters/playback'
        wait_until(lambda: client.get(cluster_play, params={'key': dual_key}).json()['entry']['source'] == 'local')
        remote_recording = store.tracks.track_detail('remote-only')['recording_id']
        saved = client.post('/api/music/playlists', json={'name': 'My collection', 'tracks': [
            {'track_id': recording, 'source_id': dual_file['id']},
            {'track_id': remote_recording}, {'track_id': local_file['recording_id']}]})
        assert saved.status_code == 200 and saved.json()['status'] == 'confirmed', saved.text
        path = saved.json()['href']
        pid = int(path.split('/')[-1])
        saved = repo.device_playlist(pid)
        first, second, third = (row['id'] for row in saved['entries'])
        assert [row['recording_id'] for row in saved['entries']] == [recording, remote_recording, local_file['recording_id']]
        assert client.get('/playlists/mixed').status_code == 404
        playlist_page = client.get(path)
        assert playlist_page.template.name == 'playlist.html'
        assert 'Export to YouTube' not in playlist_page.text
        assert 'id="local-library-link" href="/library/local"' in playlist_page.text
        assert 'My collection' in client.get('/playlists').text

        def edit(action, occurrence=first, rev=None, **options):
            data = {'revision': rev or repo.device_playlist(pid)['content_hash'], 'action': action,
                    'occurrence': occurrence, **options}
            return client.post(path + '/edit', data=data, follow_redirects=False)

        assert edit('down').status_code == 303
        assert edit('remove', rev=saved['content_hash']).status_code == 409
        assert edit('up', third).status_code == 303
        entries = repo.device_playlist(pid)['entries']
        assert [item['id'] for item in entries] == [second, third, first]
        assert edit('remove', third).status_code == 303
        assert edit('undo').status_code == 303
        assert [item['id'] for item in repo.device_playlist(pid)['entries']] == [second, third, first]

        play = f'/playback/playlist/{pid}/{first}'
        store.tracks.upsert_track('remote-exact', 'Dual video', 'Artist', '', 180, available=0)
        assert client.get(play).json()['entry']['source'] == 'local'
        (tmp_path / 'dual.mp3').rename(tmp_path / 'offline.mp3')
        store.tracks.upsert_track('remote-exact', 'Dual video', 'Artist', '', 180, available=1)
        assert client.get(play).json()['entry']['videoId'] == 'remote-exact'
        cluster_fallback = client.get(cluster_play, params={'key': dual_key}).json()['entry']
        assert cluster_fallback['source'] == 'youtube'
        assert cluster_fallback['videoId'] == 'remote-exact'
        assert cluster_fallback['recordingId'] == recording
        assert client.post('/clusters/sources', json=[dual_key]).json()[dual_key]['videoId'] == 'remote-exact'
        source_url = f'{path}/source/{first}'
        choices = client.get(source_url)
        assert choices.status_code == 200
        assert choices.json()['policy'] is None
        assert {item['source'] for item in choices.json()['sources']} == {'local', 'youtube'}
        assert client.post(source_url, data={'revision': choices.json()['revision'],
                                             'policy': 'local'}).status_code == 200
        assert client.get(play).json()['entry'] is None
        assert client.post(source_url, data={'revision': repo.device_playlist(pid)['content_hash'],
                                             'policy': 'automatic'}).status_code == 200
        assert client.get(play).json()['entry']['videoId'] == 'remote-exact'
        media_id = saved['entries'][0]['local_id']
        assert client.get(play, params={'media_id': media_id}).json() == {'entry': None}

        export_url = path + '/export'
        assert client.get(export_url).status_code == 404
        assert client.post(export_url, data={'account': account}).status_code == 404
        assert 'Check export' not in client.get('/actions').text
        assert 'YouTube identity for exports' not in client.get('/setup?tab=identities').text
        assert client.post('/setup/local-music/identity', data={'account': str(account)}).status_code == 404
        assert store.playlists.get_playlist_track_ids(source) == [dual, remote]
        assert [item['id'] for item in repo.device_playlist(pid)['entries']] == [second, third, first]
        assert edit('remove', third).status_code == 303
        added = client.post('/songs/add-to-playlist', json={'playlist_id': pid,
            'song': {'recording_id': local_file['recording_id'], 'title': 'Local only', 'artist': 'Artist'}})
        assert added.status_code == 200, added.text
        refilled = repo.device_playlist(pid)['entries']
        assert [item['id'] for item in refilled[:-1]] == [second, first]
        assert refilled[-1]['id'] != third and refilled[-1]['title'] == 'Local only'
        continuation = f'/playback/playlist/{pid}/continuation'
        assert [track['occurrenceId'] for track in client.get(continuation, params={'after': first}).json()['entries']] == [
            refilled[-1]['id'],
        ]
        assert edit('undo').status_code == 303
        assert [item['id'] for item in repo.device_playlist(pid)['entries']] == [second, first]
        assert client.get(continuation, params={'after': first}).json() == {'entries': []}

        (tmp_path / 'offline.mp3').rename(tmp_path / 'dual.mp3')
        assert client.post('/setup/local-music', data={'folder': str(tmp_path)}).status_code == 200
        wait_for_scan(app)
        assert any(row['available'] and row['recordingReference'] == RECORDING
                   for row in app.state.local_music.catalog['tracks'].values())
        store.tracks.upsert_track('remote-exact', 'Dual video', 'Artist', '', 180, available=0)
        assert client.get(play).json()['entry']['source'] == 'local'
        unavailable = client.get(path)
        assert unavailable.template.name == 'playlist.html'
        assert 'Source preference' not in unavailable.text
        assert len(unavailable.context['tracks']) == 2
        assert repo.device_playlist(pid)['entries'][1]['recording_id'] == recording


def test_saving_acoustid_key_identifies_existing_files_in_background(store, tmp_path, monkeypatch):
    monkeypatch.delenv('ACOUSTID_USER_KEY', raising=False)
    (tmp_path / 'untagged.mp3').write_bytes(b'fixture audio')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180, 'recording_tag': None})
    monkeypatch.setattr(local_identification, 'fingerprint', lambda audio, demuxer: 'fixture-fingerprint')
    sent = []

    def acoustid_response(request, *, timeout):
        sent.append(parse_qs(request.data.decode('ascii')))
        return io.BytesIO(json.dumps({'status': 'ok', 'results': [
            {'id': WORK, 'score': .98, 'recordings': [
                {'id': RECORDING, 'duration': 180, 'title': 'Recording', 'artists': [{'name': 'Artist'}]},
                {'id': OTHER_RECORDING, 'duration': 160, 'title': 'Recording', 'artists': [{'name': 'Artist'}]},
            ]}
        ]}).encode())

    monkeypatch.setattr(acoustid, '_iao', AcoustIDIAO(open_fn=acoustid_response))
    verified = []

    def recording_details(reference, **_):
        verified.append(reference)
        return {'id': reference, 'length': 180000, 'title': 'Recording', 'artist-credit': [{'name': 'Artist'}]}

    monkeypatch.setattr(musicbrainz, 'recording_details', recording_details)
    clock = {'now': 100.0}
    app = create_app(store, dict, background_work=False, now_fn=lambda: clock['now'])
    with TestClient(app, base_url='http://localhost') as client:
        notices = '/?panel=notices&fragment=1'
        assert 'id="acoustid-nudge"' not in client.get(notices).text
        assert '#setup-acoustid' not in client.get('/setup/local-music').text
        assert client.post('/setup/local-music', data={'folder': str(tmp_path)}).status_code == 200
        wait_for_scan(app)
        assert '#setup-acoustid' in client.get('/setup/local-music').text
        assert 'Set up Local music' in client.get('/?panel=unlocks').text
        assert not sent
        clock['now'] += 86400 - 1
        assert 'id="acoustid-nudge"' not in client.get(notices).text
        assert client.post('/setup/local-music', data={'folder': str(tmp_path)}).status_code == 200
        wait_for_scan(app)
        clock['now'] += 1
        attention = client.get(notices).text
        assert 'aria-label="Needs attention"' in attention
        assert 'id="acoustid-nudge"' in attention
        assert '/setup?tab=enrichment#setup-acoustid' in attention
        assert 'Needs attention' in client.get('/').text

    app = create_app(store, dict, background_work=False, now_fn=lambda: clock['now'])
    with TestClient(app, base_url='http://localhost') as client:
        assert 'id="acoustid-nudge"' in client.get(notices).text
        local = client.get('/library/local').text
        assert 'AcoustID needs setup' in local and 'Unidentified' in local
        assert 'Identify tracks' not in local
        assert not sent
        assert client.post('/onboard/acoustid/dismiss').status_code == 200
        clock['now'] += 31 * 86400
        assert 'id="acoustid-nudge"' not in client.get(notices).text
        clock['now'] -= 31 * 86400
        assert client.post('/settings/acoustid-key', data={'key': 'controlled-user'}).status_code == 204
        wait_for_identification(app)
        assert 'id="acoustid-nudge"' not in client.get(notices).text
        enrichment = client.get('/setup?tab=enrichment').text
        assert 'https://acoustid.org/api-key' in enrichment
        assert 'acoustid.org/new-application' not in enrichment
        assert 'controlled-user' not in enrichment
        assert '#setup-acoustid' not in client.get('/setup/local-music').text
        assert sent == [{'client': [acoustid.APPLICATION_KEY], 'user': ['controlled-user'], 'fingerprint': ['fixture-fingerprint'],
                         'duration': ['180'], 'meta': ['recordings'], 'format': ['json']}]
        media_id, = app.state.local_music.snapshot['files']
        assert verified == [RECORDING]
        assert 'AcoustID needs setup' not in client.get('/library/local').text
        assert app.state.local_music.catalog['tracks'][media_id]['identification']['acoustid']['id'] == WORK


def test_setup_scan_reports_progress_and_publishes_only_after_completion(store, tmp_path, monkeypatch):
    music = tmp_path / 'music'
    nested = music / 'disc' / 'extra'
    nested.mkdir(parents=True)
    (nested / '1-unreadable.mp3').write_bytes(b'bad audio')
    (nested / '2-tagged.mp3').write_bytes(b'0123456789')
    (nested / '3-unsupported.aiff').write_bytes(b'unsupported audio')
    began, finish = Event(), Event()

    def read_tags(root, row, probe):
        if Path(row['file']).name.startswith('1-'):
            return None
        began.set()
        assert finish.wait(10)
        return {'title': 'Identified mix', 'artist': 'Example artist', 'duration': 180}

    monkeypatch.setattr(local_audio_files, 'read_audio_tags', read_tags)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        setup = client.get('/setup').text
        assert 'Scan folder' in setup
        assert 'Music folder' in setup
        data = {'folder': str(music / 'disc')}
        headers = {'HX-Request': 'true'}
        assert client.post('/setup/local-music', data=data, headers={'Origin': 'https://other.test'}).status_code == 403
        denied = client.post('/setup/local-music', data={'folder': 'disc'}, headers=headers)
        assert 'Enter the full path' in denied.text
        assert client.post('/setup/local-music', data=data, headers=headers).status_code == 200
        try:
            assert began.wait(10)
            progress = client.get('/setup/local-music').text
            assert 'Scanning music folder' in progress
            assert 'every 1s"' in progress
            assert client.post('/setup/local-music', data=data, headers=headers).status_code == 200
            assert not app.state.local_music.catalog['tracks']
        finally:
            finish.set()
        wait_for_scan(app)
        complete = client.get('/setup/local-music').text
        assert 'Scan complete. Some files could not be read.' in complete
        assert 'in catalog' not in complete
        assert 'Identify tracks' not in complete
        assert 'every 1s"' not in complete
        assert 'unreadable.mp3' not in complete
        review = client.get('/library/local').text
        assert 'Unreadable files · 1' in review
        assert 'extra/1-unreadable.mp3' in review
        assert 'Unsupported files · 1' in review
        assert 'extra/3-unsupported.aiff' in review
        assert 'href="/library/local" class="active" aria-current="page"' in review
        assert 'Identified mix' in client.get('/search/omni?q=Identified').text


def test_folder_check_scans_new_browser_audio_in_every_folder_and_queues_matching(store, tmp_path, monkeypatch):
    folders = [tmp_path / 'first', tmp_path / 'second']
    for folder in folders:
        folder.mkdir()
    first_probe, release_probe = Event(), Event()

    def read_tags(root, row, probe):
        if row['file'] == 'one.oga':
            first_probe.set()
            assert release_probe.wait(10)
        return {'title': Path(row['file']).stem, 'artist': 'Local artist', 'duration': 180}

    monkeypatch.setattr(local_audio_files, 'read_audio_tags', read_tags)
    monkeypatch.setattr(local_audio_files, 'audio_digest', lambda root, row, decoder: row['file'])
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        for folder in folders:
            assert client.post('/setup/local-music', data={'folder': str(folder)}).status_code == 200
            wait_for_scan(app)
        music = app.state.local_music
        initial_revision = music.library_revision
        music.check_folders()
        assert music.progress is None and music.library_revision == initial_revision

        acoustic_matches(store, monkeypatch, {})
        matched = []
        monkeypatch.setattr(music, '_identify_audio', lambda root, row: (
            matched.append(row['file']) or {'reason': 'no_match'}))
        files = [folders[0] / 'one.oga', folders[0] / 'two.m4b', folders[1] / 'three.weba']
        for path in files:
            path.write_bytes(path.name.encode())
        music.check_folders()
        try:
            assert first_probe.wait(10)
            with music.lock:
                assert str(folders[1]) in music._auto_scan_queue
        finally:
            release_probe.set()
        wait_until(lambda: len(music.snapshot['files']) == 3 and music.progress is None)
        wait_until(lambda: len(matched) == 3)
        assert {row['file'] for row in music.snapshot['files'].values()} == {path.name for path in files}
        for media_id, row in music.snapshot['files'].items():
            response = client.get(f'/local-audio/{media_id}')
            assert response.status_code == 200
            assert response.headers['content-type'] == local_music.AUDIO_FORMATS[Path(row['file']).suffix][0]
        wait_for_identification(app)
        unchanged = music.library_revision
        music.check_folders()
        assert music.progress is None and music.library_revision == unchanged


def test_folder_check_recovers_an_empty_registered_folder_after_it_returns(store, tmp_path):
    folder = tmp_path / 'music'
    folder.mkdir()
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(folder)}).status_code == 200
        wait_for_scan(app)
        music = app.state.local_music
        moved = folder.rename(tmp_path / 'disconnected')
        music.check_folders()
        assert music.snapshot['folders'][str(folder)]['available'] is False
        moved.rename(folder)
        music.check_folders()
        wait_until(lambda: music.progress is None and
                   music.snapshot['folders'][str(folder)].get('available', True))


def test_new_file_scan_keeps_unchanged_audio_verification(store, tmp_path, monkeypatch):
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda root, row, probe: {
        'title': row['file'], 'duration': 180,
    })
    monkeypatch.setattr(local_audio_files, 'audio_digest', lambda root, row, decoder: row['file'])
    (tmp_path / 'existing.mp3').write_bytes(b'existing')
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(tmp_path)}).status_code == 200
        wait_for_scan(app)
        music = app.state.local_music
        identity, = music.snapshot['files']
        existing = music.snapshot['files'][identity]
        verification = {'complete': True, 'revision': existing['revision'], 'reference': RECORDING}
        music._publish({**music.snapshot, 'files': {identity: {**existing, 'audio_verification': verification}}})
        (tmp_path / 'new.mp3').write_bytes(b'new')
        music.check_folders()
        wait_until(lambda: len(music.snapshot['files']) == 2 and music.progress is None)
        assert music.snapshot['files'][identity]['audio_verification'] == verification


def test_folder_monitor_checks_on_start_and_each_minute(store, monkeypatch):
    from yt_playlist.web.background_jobs import BackgroundJobs, FOLDER_CHECK_SECONDS

    app = create_app(store, dict, background_work=False)
    checks, scheduled = [], []
    monkeypatch.setattr(app.state.local_music, 'check_folders', lambda: checks.append('check'))
    monkeypatch.setattr(app.state.local_music, 'schedule_identification', lambda: checks.append('schedule'))
    jobs = BackgroundJobs(app.state.ctx)
    monkeypatch.setattr(app.state.ctx.work, 'schedule', lambda name, target, **kw: scheduled.append((name, target, kw)))
    jobs.start(full=True)
    entry = next(item for item in scheduled if item[0] == 'local folders')
    assert entry[2]['interval'] == FOLDER_CHECK_SECONDS == 60
    assert entry[2]['delay'] == 0
    entry[1]()
    assert checks == ['check', 'schedule']


def test_rescanning_same_folder_during_active_scan_redirects_while_other_folders_wait(store, tmp_path, monkeypatch):
    first = tmp_path / 'first'
    second = tmp_path / 'second'
    first.mkdir()
    second.mkdir()
    (first / 'a.mp3').write_bytes(b'audio-a')
    (second / 'b.mp3').write_bytes(b'audio-b')
    began, finish = Event(), Event()

    def held_tags(root, row, probe):
        began.set()
        assert finish.wait(10)
        return {'title': 'Song', 'duration': 180}

    monkeypatch.setattr(local_audio_files, 'read_audio_tags', held_tags)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        started = client.post('/setup/local-music', data={'folder': str(first)}, follow_redirects=False)
        assert started.status_code == 303
        try:
            assert began.wait(10)
            same = client.post('/setup/local-music', data={'folder': str(first)}, follow_redirects=False)
            assert same.status_code == 303
            assert same.headers['location'] == '/setup?tab=local-music'
            other = client.post('/setup/local-music', data={'folder': str(second)}, follow_redirects=False)
            assert other.status_code == 200
            assert 'Wait for the current Local music task to finish.' in other.text
            app.state.local_music.cancel_scan()
            while_canceling = client.post('/setup/local-music', data={'folder': str(first)}, follow_redirects=False)
            assert while_canceling.status_code == 200
            assert 'Wait for the current Local music task to finish.' in while_canceling.text
        finally:
            finish.set()
        wait_for_scan(app)


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires FFmpeg audio tools')
@pytest.mark.parametrize('extension,codec,container', [
    ('.oga', 'libvorbis', 'ogg'), ('.weba', 'libopus', 'webm'), ('.m4b', 'aac', 'mp4'),
])
def test_new_audio_extensions_are_probed_and_served(store, tmp_path, extension, codec, container):
    path = tmp_path / f'clip{extension}'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=duration=1',
                    '-c:a', codec, '-f', container, str(path)], check=True, timeout=15)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(tmp_path)}).status_code == 200
        wait_for_scan(app)
        media_id, = app.state.local_music.snapshot['files']
        row = app.state.local_music.snapshot['files'][media_id]
        assert row['duration'] == 1 and row['audio_digest']
        response = client.get(f'/local-audio/{media_id}')
        assert response.status_code == 200 and response.content == path.read_bytes()
        assert response.headers['content-type'] == local_music.AUDIO_FORMATS[extension][0]


@pytest.mark.parametrize('interrupt', ['cancel', 'disconnect', 'permission'])
def test_interrupted_rescan_keeps_published_sources_until_successful_retry(store, tmp_path, monkeypatch, interrupt):
    music = tmp_path / 'music'
    music.mkdir()
    (music / 'first.mp3').write_bytes(b'first recording')
    began, finish = Event(), Event()
    permission_lost = interrupt == 'permission'

    def read_tags(root, row, probe):
        if row['file'] == 'second.mp3':
            began.set()
            assert finish.wait(10)
            if permission_lost:
                raise PermissionError(row['file'])
        return {'title': row['file'], 'duration': 180}

    monkeypatch.setattr(local_audio_files, 'read_audio_tags', read_tags)
    app = create_app(store, dict, background_work=False)
    headers = {'HX-Request': 'true'}
    with TestClient(app, base_url='http://localhost', headers=headers) as client:
        setup = '/setup/local-music'
        data = {'folder': str(music)}
        client.post(setup, data=data)
        wait_for_scan(app)
        published = app.state.local_music.snapshot
        media_id, = published['files']
        media = f'/local-audio/{media_id}'

        (music / 'second.mp3').write_bytes(b'second recording')
        client.post(setup, data=data)
        try:
            assert began.wait(10)
            assert client.get(media).content == b'first recording'
            if interrupt == 'cancel':
                assert 'Cancel scan' in client.get(setup).text
                response = client.post(f'{setup}/cancel')
                assert 'Canceling scan' in response.text
            elif interrupt == 'disconnect':
                offline = music.rename(tmp_path / 'offline')
                music.mkdir()
                assert client.get(media).status_code == 404
        finally:
            finish.set()
        wait_for_scan(app)
        assert app.state.local_music.snapshot['files'] == published['files']
        assert app.state.local_music.snapshot['folders'][str(music)].get('available', True) == (interrupt != 'disconnect')
        if interrupt == 'cancel':
            assert 'Scan canceled.' in client.get(setup).text
        else:
            assert 'Scan incomplete.' in client.get(setup).text
        if interrupt == 'disconnect':
            music.rmdir()
            offline.rename(music)
        permission_lost = False
        assert client.get(media).content == b'first recording'

        client.post(setup, data=data)
        wait_for_scan(app)
        files = app.state.local_music.snapshot['files']
        assert len(files) == 2 and media_id in files
        assert client.get(media).content == b'first recording'


def test_restart_resumes_probing_an_incomplete_scan(store, tmp_path, monkeypatch):
    for name in ('first.wav', 'second.wav'):
        (tmp_path / name).write_bytes(b'fixture')
    failures = {'second.wav'}
    probed = []

    def read_tags(root, row, probe):
        probed.append(row['file'])
        if row['file'] in failures:
            raise PermissionError(row['file'])
        return {'title': row['file'], 'artist': 'Artist', 'duration': 180}

    monkeypatch.setattr(local_audio_files, 'read_audio_tags', read_tags)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_scan(app)
        assert not app.state.local_music.snapshot.get('folders')
        assert probed == ['first.wav', 'second.wav']

    failures.clear()
    restarted = create_app(store, dict, background_work=False)
    with TestClient(restarted, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_scan(restarted)
        assert probed == ['first.wav', 'second.wav', 'second.wav']
        assert len(restarted.state.local_music.snapshot['files']) == 2
        assert store.settings.get_setting(local_music.SCAN_CHECKPOINT) is None


@pytest.mark.parametrize('tag, results, label', [
    (OTHER_RECORDING, (FingerprintMatch(RECORDING, WORK, .99),), 'File tags conflict with the match'),
    (None, (FingerprintMatch(RECORDING, WORK, .99), FingerprintMatch(OTHER_RECORDING, WORK, .97)),
     'Recording match needs review'),
    (None, (FingerprintMatch(RECORDING, WORK, .94),), 'No strong fingerprint match'),
])
def test_conflicting_or_weak_fingerprint_evidence_stays_unidentified(store, tmp_path, monkeypatch, tag, results, label):
    (tmp_path / 'track.mp3').write_bytes(b'fixture audio')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {
        'title': 'Recording', 'artist': 'Artist', 'duration': 180, 'recording_tag': tag,
    })
    monkeypatch.setattr(acoustid, 'configured', lambda _: True)
    monkeypatch.setattr(local_identification, 'fingerprint', lambda *_: 'fixture-fingerprint')
    monkeypatch.setattr(acoustid, 'lookup', lambda *_, **__: results)
    def candidate_details(reference, **_):
        assert not tag, 'Conflicting evidence must not request metadata'
        return {'id': reference, 'title': 'Candidate mix', 'artist-credit': [{'name': 'Artist'}]}

    monkeypatch.setattr(musicbrainz, 'recording_details', candidate_details)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_scan(app)
        wait_for_identification(app)
        review = client.get('/library/local').text
        assert label in review
        media, = app.state.local_music.snapshot['files']
        assert app.state.local_music.identity_review(media)['match'] is None
        panel = client.get(f'/library/local/{media}/review').text
        assert label in panel and 'Unidentified' in panel
        if tag:
            assert 'Confirm recording' not in panel


@pytest.mark.parametrize('named', [True, False])
def test_local_identification_details_leave_ambiguous_files_unidentified_across_restart(store, tmp_path, monkeypatch, named):
    (tmp_path / 'track.mp3').write_bytes(b'fixture audio')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    acoustic_matches(store, monkeypatch, {})
    acoustic_calls = []

    def acoustics(*_, **__):
        acoustic_calls.append(1)
        return [FingerprintMatch(RECORDING, WORK, .99, 'First mix' if named else '',
                                 'Artist' if named else '', 180),
                FingerprintMatch(OTHER_RECORDING, WORK, .97, 'Other mix', 'Other artist', 180)]

    monkeypatch.setattr(acoustid, 'lookup', acoustics)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'First mix', 'artist-credit': [{'name': 'Artist'}], 'length': 180000})
    app = create_app(store, dict, background_work=False, now_fn=lambda: 1000)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_scan(app)
        wait_for_identification(app)
        media, = app.state.local_music.snapshot['files']
        music = app.state.local_music
        panel = client.get(f'/library/local/{media}/review').text
        assert 'No recording to confirm yet.' in panel
        assert 'Confirm recording' not in panel
        assert len(music.snapshot['files'][media]['identity_evidence']['candidates']) == 2
        assert music.identity_review(media)['match'] is None
        assert client.get(f'/local-audio/{media}').content == b'fixture audio'
        evidence = music.snapshot['files'][media]['identity_evidence']
    restarted = create_app(store, dict, background_work=False, now_fn=lambda: 1061)
    with TestClient(restarted, base_url='http://localhost') as client:
        wait_for_identification(restarted)
        music = restarted.state.local_music
        panel = client.get(f'/library/local/{media}/review').text
        assert 'Recording match needs review' in panel and 'Confirm recording' not in panel
        assert music.identity_review(media)['match'] is None
        assert music.snapshot['files'][media]['identity_evidence'] == evidence
        assert len(acoustic_calls) == 1
        assert 'identity_retry' not in music.snapshot
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_scan(restarted)
        wait_for_identification(restarted)
        assert music.identity_review(media)['match'] is None
        assert music.snapshot['files'][media]['identity_evidence'] == evidence
        assert len(acoustic_calls) == 1


def test_candidate_details_retry_after_restart_without_identifying_or_refingerprinting(store, tmp_path, monkeypatch):
    (tmp_path / 'track.mp3').write_bytes(b'fixture audio')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    acoustic_matches(store, monkeypatch, {})
    acoustic_calls, metadata_calls = [], []
    now = 1000

    def acoustics(*_, **__):
        acoustic_calls.append(1)
        return [FingerprintMatch(RECORDING, WORK, .99, duration=180),
                FingerprintMatch(OTHER_RECORDING, WORK, .93, 'Other mix', 'Artist', 180)]

    def details(reference, **_):
        metadata_calls.append(reference)
        if now < 4600:
            raise IntegrationUnavailable('musicbrainz', 'Fixture cooldown', 4600)
        return {'id': reference, 'title': 'Studio mix' if reference == RECORDING else 'Other mix', 'length': 180000,
                'artist-credit': [{'name': 'Artist'}], 'disambiguation': 'Original studio recording',
                'releases': [{'title': 'Original album'}]}

    monkeypatch.setattr(acoustid, 'lookup', acoustics)
    monkeypatch.setattr(musicbrainz, 'recording_details', details)
    app = create_app(store, dict, background_work=False, now_fn=lambda: now)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_until(lambda: app.state.local_music.identification_progress is None
                   and any(candidate.get('metadata_retry_at') == 4600
                           for row in app.state.local_music.snapshot['files'].values()
                           for candidate in row.get('identity_evidence', {}).get('candidates', ())))
        media, = app.state.local_music.snapshot['files']
        review = app.state.local_music.identity_review(media)
        assert review['match'] is None and not review['evidence']['candidates'][0]['reviewable']
        response = client.post(f'/track/{media}/recording-review/confirm', data={
            'token': review['token'], 'recording': RECORDING})
        assert 'This recording changed' in response.text
        assert 'X-Local-Recording-Selected' not in response.headers
        assert app.state.local_music.identity_review(media)['match'] is None
        evidence = app.state.local_music.snapshot['files'][media]['identity_evidence']

    now = 4601
    restarted = create_app(store, dict, background_work=False, now_fn=lambda: now)
    with TestClient(restarted, base_url='http://localhost') as client:
        wait_for_identification(restarted)
        music = restarted.state.local_music
        review = music.identity_review(media)
        candidate = review['evidence']['candidates'][0]
        assert len(acoustic_calls) == 1 and metadata_calls == [
            RECORDING, OTHER_RECORDING, RECORDING, OTHER_RECORDING]
        assert review['match'] is None and review['reason'] == 'ambiguous'
        assert candidate['reviewable'] and candidate['title'] == 'Studio mix'
        assert candidate['disambiguation'] == 'Original studio recording'
        assert candidate['releases'] == ['Original album']
        assert all(candidate[field] == evidence['candidates'][0][field]
                   for field in ('recording_id', 'acoustid_id', 'score', 'duration', 'contender', 'confirmable'))
        panel = client.get(f'/track/{media}/recording-review').text
        assert 'Studio mix' in panel and 'Original studio recording' in panel and 'Original album' in panel
        assert 'Confirm recording' in client.get(f'/library/local/{media}/review').text
        response = client.post(f'/track/{media}/recording-review/confirm', data={
            'token': review['token'], 'recording': RECORDING})
        assert response.headers['X-Local-Recording-Selected'] == RECORDING
        wait_for_identification(restarted)
        assert music.identity_review(media)['match']['recording_id'] == RECORDING


def test_candidate_cover_retry_deadline_and_visible_choices_survive_restart(store, tmp_path, monkeypatch):
    from yt_playlist.providers import coverart

    (tmp_path / 'track.mp3').write_bytes(b'fixture audio')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    acoustic_matches(store, monkeypatch, {})
    clock = [1000]
    acoustic_calls, metadata_calls, cover_calls = [], [], []

    def acoustics(*_, **__):
        acoustic_calls.append(1)
        return [FingerprintMatch(RECORDING, WORK, .93, 'Song', 'Artist', 180)]

    def details(reference, **_):
        metadata_calls.append(reference)
        return {'id': reference, 'title': 'Song', 'length': 180000,
                'artist-credit': [{'name': 'Artist'}],
                'releases': [{'id': OTHER_RECORDING, 'title': 'Album'}]}

    def cover(releases):
        cover_calls.append(releases)
        if len(cover_calls) == 1:
            raise TimeoutError('Temporary cover outage')
        return 'https://example.org/candidate.jpg'

    monkeypatch.setattr(acoustid, 'lookup', acoustics)
    monkeypatch.setattr(musicbrainz, 'recording_details', details)
    monkeypatch.setattr(coverart, 'front_cover', cover)
    app = create_app(store, dict, background_work=False, now_fn=lambda: clock[0])
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        music = app.state.local_music
        wait_until(lambda: bool(music.snapshot.get('files')) and music.identification_progress is None
                   and any(row.get('identity_evidence', {}).get('candidates', [{}])[0].get('artwork_retry_at')
                           for row in music.snapshot['files'].values()))
        media, = music.snapshot['files']
        row = music.snapshot['files'][media]
        retry_at = row['identity_evidence']['candidates'][0]['artwork_retry_at']
        assert list(music._pending_identification())[0][2] == retry_at > clock[0]
        assert 'Confirm recording' in client.get(f'/library/local/{media}/review').text
        assert len(cover_calls) == len(metadata_calls) == len(acoustic_calls) == 1

    clock[0] = retry_at - 1
    restarted = create_app(store, dict, background_work=False, now_fn=lambda: clock[0])
    with TestClient(restarted, base_url='http://localhost') as client:
        music = restarted.state.local_music
        assert list(music._pending_identification())[0][2] == retry_at
        assert music.identity_review(media)['review_candidates'][0]['reviewable']
        assert 'Confirm recording' in client.get(f'/library/local/{media}/review').text
        assert len(cover_calls) == 1

    clock[0] = retry_at + 1
    recovered = create_app(store, dict, background_work=False, now_fn=lambda: clock[0])
    with TestClient(recovered, base_url='http://localhost') as client:
        wait_for_identification(recovered)
        candidate = recovered.state.local_music.snapshot['files'][media]['identity_evidence']['candidates'][0]
        assert candidate['thumbnail'] == 'https://example.org/candidate.jpg'
        assert len(cover_calls) == 2 and len(acoustic_calls) == len(metadata_calls) == 1
        assert candidate['confirmable'] and not recovered.state.local_music.identity_review(media)['match']
        panel = client.get(f'/library/local/{media}/review').text
        assert 'https://example.org/candidate.jpg' in panel and 'Confirm recording' in panel


@pytest.mark.parametrize('missing', ['both', 'title', 'artist'])
def test_recording_review_cannot_confirm_a_candidate_without_identifying_details(store, tmp_path, monkeypatch, missing):
    (tmp_path / 'track.mp3').write_bytes(b'fixture audio')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    acoustic_matches(store, monkeypatch, {})
    monkeypatch.setattr(acoustid, 'lookup', lambda *_, **__: [FingerprintMatch(
        RECORDING, WORK, .94, 'Named recording' if missing == 'artist' else '',
        'Artist' if missing == 'title' else '', 180)])
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Named recording' if missing == 'artist' else '',
        'artist-credit': [{'name': 'Artist'}] if missing == 'title' else []})
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_scan(app)
        wait_for_identification(app)
        media, = app.state.local_music.snapshot['files']
        review = app.state.local_music.identity_review(media)
        panel = client.get(f'/library/local/{media}/review').text
        assert 'No strong fingerprint match' in panel
        assert 'Confirm recording' not in panel and RECORDING not in panel
        assert not app.state.local_music.review_identity(media, review['token'], 'confirm', RECORDING)
        association = client.get(f'/track/{media}/recording-review').text
        assert RECORDING not in association
        assert 'Confirm recording' not in association
        assert not list(app.state.local_music._pending_identification())
        assert client.get(f'/local-audio/{media}').content == b'fixture audio'


def test_untagged_file_artist_conflict_requires_a_deliberate_confirmation(store, tmp_path, monkeypatch):
    (tmp_path / 'Sia - Chandelier.mp3').write_bytes(b'fixture audio')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 216})
    acoustic_matches(store, monkeypatch, {b'fixture audio': RECORDING})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Chandelier', 'length': 216000,
        'artist-credit': [{'name': 'Sam Tsui'}]})
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_identification(app)
        music = app.state.local_music
        media, = music.snapshot['files']
        review = music.identity_review(media)
        assert review['match'] is None and review['reason'] == 'ambiguous'
        assert review['review_candidates'][0]['artist_conflict']
        panel = client.get(f'/track/{media}/recording-review').text
        assert 'The artist name differs from this file.' in panel
        assert 'Confirm despite artist difference' in panel
        assert 'recording-review/confirm_conflict' in panel
        assert client.post(f'/track/{media}/recording-review/confirm', data={
            'token': review['token'], 'recording': RECORDING}).headers.get('X-Local-Recording-Selected') is None
        assert music.identity_review(media)['match'] is None
        confirmed = client.post(f'/track/{media}/recording-review/confirm_conflict', data={
            'token': review['token'], 'recording': RECORDING})
        assert confirmed.headers['X-Local-Recording-Selected'] == RECORDING
        wait_for_identification(app)
        assert music.identity_review(media)['match']['recording_id'] == RECORDING
        identified = music.identity_review(media)
        assert music.review_identity(media, identified['token'], 'undo', None)
        wait_for_identification(app)
        assert music.edit_metadata(media, {'artist': 'Sam Tsui'})
        corrected = music.identity_review(media)
        assert not corrected['review_candidates'][0]['artist_conflict']
        assert client.post(f'/track/{media}/recording-review/confirm', data={
            'token': corrected['token'], 'recording': RECORDING}).headers['X-Local-Recording-Selected'] == RECORDING
        wait_for_identification(app)
        assert music.identity_review(media)['match']['recording_id'] == RECORDING


@pytest.mark.parametrize('loss', ['hidden', 'denied'])
def test_flatpak_revoked_folder_access_has_specific_recovery_without_losing_tracks(store, tmp_path, monkeypatch, loss):
    import shlex

    monkeypatch.setenv('FLATPAK_ID', 'com.tuneconsole.TuneConsole')
    root = tmp_path / "Music 'n' mixes"
    root.mkdir()
    (root / 'song.mp3').write_bytes(b'fixture audio')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'title': 'Song', 'duration': 180})
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(root)})
        wait_for_scan(app)
        ids = set(app.state.local_music.catalog['tracks'])
        assert len(ids) == 1
        sources = [tuple(row) for row in store.conn.execute('SELECT id,local_id,recording_id FROM track_sources')]
        with monkeypatch.context() as revoked:
            original_dir = Path.is_dir
            original_access = os.access
            if loss == 'hidden':
                revoked.setattr(Path, 'is_dir', lambda path: False if path == root else original_dir(path))
            revoked.setattr(os, 'access', lambda path, mode: False if Path(path) == root else original_access(path, mode))
            response = client.post('/setup/local-music', data={'folder': str(root)})
            assert 'Restore TuneConsole' in response.text
            for path in ('/setup/local-music', '/setup/local-music?library=true'):
                body = client.get(path).text
                assert 'Restore folder access in Flatpak' in body
                assert 'TuneConsole still has permission to read it' in body
                from html import unescape
                command = re.search(r'<pre><code>(.*?)</code></pre>', body).group(1)
                assert shlex.split(unescape(command)) == ['flatpak', 'override', '--user',
                    '--filesystem=' + str(root) + ':ro', 'com.tuneconsole.TuneConsole']
            assert set(app.state.local_music.catalog['tracks']) == ids
            assert not app.state.local_music.snapshot['folders'][str(root)]['available']
        client.post('/setup/local-music', data={'folder': str(root)})
        wait_for_scan(app)
        assert app.state.local_music.snapshot['folders'][str(root)].get('available', True)
        assert set(app.state.local_music.catalog['tracks']) == ids
        assert sources == [tuple(row) for row in store.conn.execute('SELECT id,local_id,recording_id FROM track_sources')]
        assert 'Restore folder access in Flatpak' not in client.get('/setup/local-music').text


def test_registering_and_removing_folders_preserves_identified_sources(store, tmp_path, monkeypatch):
    first_root = tmp_path / 'First folder'
    second_root = tmp_path / 'Second folder'
    nested = first_root / 'disc'
    nested.mkdir(parents=True)
    second_root.mkdir()
    first = nested / 'track.mp3'
    second = second_root / 'track.mp3'
    first.write_bytes(b'first audio')
    second.write_bytes(b'second audio')
    alias = tmp_path / 'Folder alias'
    alias.symlink_to(first_root, target_is_directory=True)
    probed = []

    def read_tags(root, row, probe):
        probed.append(root)
        return {'title': root.name, 'artist': 'Artist', 'duration': 120, 'recording_tag': None}

    monkeypatch.setattr(local_audio_files, 'read_audio_tags', read_tags)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': first_root.name if reference == RECORDING else second_root.name,
        'length': 120000, 'artist-credit': [{'name': 'Artist'}],
    })
    acoustic_matches(store, monkeypatch, {b'first audio': RECORDING, b'second audio': OTHER_RECORDING})

    app = create_app(store, dict, background_work=False)
    local = app.state.local_music
    with TestClient(app, base_url='http://localhost') as client:
        for root in (first_root, second_root):
            client.post('/setup/local-music', data={'folder': str(root)})
            wait_for_scan(app)
            wait_for_identification(app)
        first_id, second_id = local.catalog['tracks']
        local_sources = store.tracks.local_sources.local_playback_sources
        before = {row['local_id']: row for row in local_sources()}
        snapshot = local.snapshot
        decision = snapshot['files'][first_id]['identification']
        for folder in (nested, tmp_path):
            assert 'overlaps a registered music folder' in client.post(
                '/setup/local-music', data={'folder': str(folder)}).text
            assert local.snapshot is snapshot
        client.post('/setup/local-music', data={'folder': str(alias)})
        wait_for_scan(app)
        assert probed == [first_root, second_root]
        assert set(local.catalog['tracks']) == {first_id, second_id}

        first_root.rename(tmp_path / 'Drive disconnected')
        first_root.mkdir()
        assert client.get(f'/local-audio/{first_id}').status_code == 404
        assert [row['local_id'] for row in local_sources()] == [second_id]
        assert 'TuneConsole still has permission to read it' in client.get('/setup/local-music').text
        assert 'Restore TuneConsole' in client.post('/setup/local-music', data={'folder': str(first_root)}).text
        assert set(local.catalog['tracks']) == {first_id, second_id}
        assert before[first_id]['identity_key'] in store.rec_query.library_keys()
        first_root.rmdir()
        (tmp_path / 'Drive disconnected').rename(first_root)
        client.post('/setup/local-music', data={'folder': str(first_root)})
        wait_for_scan(app)
        assert client.get(f'/local-audio/{first_id}').content == b'first audio'
        assert {row['local_id']: row for row in local_sources()} == before

        assert client.post('/setup/local-music/remove', data={'folder': str(first_root)},
                           follow_redirects=False).status_code == 303
        assert set(local.catalog['tracks']) == {second_id}
        assert first.read_bytes() == b'first audio'
        assert client.get(f'/local-audio/{first_id}').status_code == 404
        assert client.get(f'/local-audio/{second_id}').content == b'second audio'

    restarted = create_app(store, dict, background_work=False)
    with TestClient(restarted, base_url='http://localhost') as client:
        assert set(restarted.state.local_music.catalog['tracks']) == {second_id}
        client.post('/setup/local-music', data={'folder': str(first_root)})
        wait_for_scan(restarted)
        assert set(restarted.state.local_music.catalog['tracks']) == {first_id, second_id}
        assert restarted.state.local_music.snapshot['files'][first_id]['identification'] == decision
        assert client.get(f'/local-audio/{first_id}').content == b'first audio'
        assert {row['local_id']: row for row in local_sources()} == before


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires FFmpeg audio tools')
def test_local_artwork_is_served_for_the_registered_revision(store, tmp_path, monkeypatch):
    track = tmp_path / 'covered.mp3'
    cover = tmp_path / 'cover.jpg'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=red:s=24x24',
                    '-c:v', 'mjpeg', '-threads:v', '1', '-frames:v', '1', str(cover)], check=True, timeout=10)
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=duration=3', '-i', str(cover),
                    '-map', '0:a', '-map', '1:v', '-c:v', 'copy', '-disposition:v', 'attached_pic',
                    '-metadata', 'title=Recording', str(track)], check=True, timeout=10)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Recording', 'length': 3000, 'artist-credit': [{'name': 'Artist'}],
    })
    acoustic_matches(store, monkeypatch, {track.read_bytes(): RECORDING})
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_scan(app)
        media_id, = app.state.local_music.snapshot['files']
        wait_for_identification(app)
        entry = app.state.local_music.catalog['tracks'][media_id]['entry']
        assert entry['thumbnail'] in client.get(entry['href']).text
        artwork = client.get(entry['thumbnail'])
        assert artwork.headers['content-type'] == 'image/jpeg'
        assert artwork.content.startswith(b'\xff\xd8')
        track.rename(tmp_path / 'moved.mp3')
        assert client.get(entry['thumbnail']).status_code == 404


def test_saved_verified_local_file_completes_musicbrainz_metadata_once(store, tmp_path, monkeypatch):
    audio = tmp_path / 'Song.mp3'
    audio.write_bytes(b'fixture audio')
    old_match = {'recording_id': RECORDING, 'title': 'Song', 'artist': 'Artist',
                 'verified': True, 'matcher': local_identification.MATCHER_VERSION,
                 'release_references': ['old']}
    saved = {'folders': {str(tmp_path): {'available': True}}, 'files': {'saved-file': {
        'root': str(tmp_path), 'file': audio.name, 'revision': local_music.file_revision(audio.stat()),
        'duration': 180, 'title': 'Song', 'tagged': False, 'identification': old_match,
        'identity_evidence': {'reason': 'identified'},
    }}}
    store.tracks.publish_local_music(saved, 10)
    original = store.conn.execute('SELECT recording_id FROM track_sources WHERE local_id=?',
                                  ('saved-file',)).fetchone()[0]
    calls = []

    def details(reference, **_kwargs):
        calls.append(reference)
        return {'id': reference, 'first-release-date': '2000-01-01', 'releases': [
            {'id': 'a', 'title': 'First album', 'date': '2000-01-01'},
            {'id': 'b', 'title': 'Later collection', 'date': '2010-05-01'},
        ]}

    monkeypatch.setattr(musicbrainz, 'recording_details', details)
    monkeypatch.setattr(local_identification, 'fingerprint', lambda *_args: pytest.fail('audio was fingerprinted again'))
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        wait_for_identification(app)
        match = app.state.local_music.snapshot['files']['saved-file']['identification']
        assert match['recording_id'] == RECORDING and match['year'] == '2000'
        assert [release['title'] for release in match['release_details']] == [
            'First album', 'Later collection']
        source = store.conn.execute('SELECT recording_id,album,mb_year FROM track_sources WHERE local_id=?',
                                    ('saved-file',)).fetchone()
        assert (source['recording_id'], source['album'], source['mb_year']) == (original, None, '2000')
        assert client.get('/songs/metadata', params={'local_id': 'saved-file'}).json()['metadata']['orig_year'] == '2000'
    restarted = create_app(store, dict, background_work=False)
    with TestClient(restarted, base_url='http://localhost'):
        wait_for_identification(restarted)
    assert calls == [RECORDING]


def test_local_music_survives_app_restart_and_uses_library_views_and_range_playback(store, tmp_path, monkeypatch):
    from tests.home_fixture_support import returning_listener

    music = tmp_path / 'music'
    music.mkdir()
    audio = music / 'fixture.mp3'
    audio.write_bytes(b'0123456789')
    unknown = music / 'unknown.mp3'
    unknown.write_bytes(b'9876543210')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda root, row, probe: (
        {'duration': 180, 'title': 'Identified mix', 'artist': 'Example artist', 'recording_tag': RECORDING}
        if Path(row['file']).name == audio.name else {
            'duration': 180, 'title': 'Unidentified remix'}))
    acoustic_matches(store, monkeypatch, {audio.read_bytes(): RECORDING, b'recognizable audio': OTHER_RECORDING})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, *, store: {
        'id': reference, 'title': 'Identified mix' if reference == RECORDING else 'Unidentified remix', 'length': 180000,
        'artist-credit': [{'name': 'Example artist'}],
        'first-release-date': '2004-05-01',
        'releases': [{'id': 'release-id', 'title': 'Example album'}],
        'relations': [{'type-id': musicbrainz.PERFORMANCE_RELATION, 'direction': 'forward',
                       'work': {'id': WORK, 'title': 'Shared composition'}}],
    })
    monkeypatch.setattr(musicbrainz, '_get', lambda path, params: {'id': RECORDING, 'relations': []})
    store.tracks.upsert_track('remote-version', 'Acoustic mix', 'Different artist', '', 1, 1)
    store.tracks.upsert_track('remote-exact', 'Exact mix on YouTube', 'Example artist', '', 1, 1)
    store.tracks.upsert_track('remote-unknown', 'Unconfirmed mix', 'Example artist', '', 1, 1)
    store.tracks.upsert_track('remote-copy', 'Second video of exact recording', 'Example artist', '', 180)
    exact = store.tracks.track_detail('remote-exact')['recording_id']
    store.tracks.associate_youtube_item('remote-copy', exact, source='test', evidence={'verified': True},
                                      now=9, same_recording=True)
    store.tracks.edit_recording_relationships('remote-version', 'link', now=10,
                                              kind='performance_of', title='Shared composition',
                                              scheme='musicbrainz', work_reference=WORK)
    store.tracks.edit_recording_relationships('remote-exact', 'confirm_musicbrainz_recording', now=10,
                                              reference=RECORDING, candidate={
        'scheme': 'musicbrainz', 'recording_reference': RECORDING, 'work_reference': WORK,
        'title': 'Shared composition', 'matcher_version': 'fixture',
    }, expected_recording=exact)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        # #1906: identification belongs on the fingerprinted local source,
        # not on the YouTube row, even when its retained reference is confirmed.
        detail = client.get('/track/remote-exact')
        assert detail.status_code == 200
        assert 'https://musicbrainz.org/recording/' + RECORDING not in detail.text
        assert store.tracks.musicbrainz_recordings_for_videos(['remote-exact']) == {'remote-exact': RECORDING}
        response = client.post('/setup/local-music', data={'folder': str(music)}, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers['location'] == '/setup?tab=local-music'
        wait_for_identification(app)
        setup = client.get('/setup/local-music').text
        assert 'Identify tracks' not in setup
        assert 'type="password"' not in setup
        assert client.post('/library/local/identify').status_code == 404
        media_id = next(identity for identity, row in app.state.local_music.snapshot['files'].items()
                        if row['file'] == 'fixture.mp3')
        sources = {row['local_id']: row for row in store.tracks.local_sources.local_playback_sources()}
        unverified, = sources.keys() - {media_id}
        assert sources[media_id]['recording_id'] == exact and sources[media_id]['video_id'] is None
        assert store.conn.execute('SELECT mb_year FROM track_sources WHERE local_id=?',
                                  (media_id,)).fetchone()[0] == '2004'
        assert sources[unverified]['recording_id'] != exact and sources[unverified]['video_id'] is None
        assert app.state.local_music.catalog['tracks'][unverified]['identification'] is None
        rating_url = f'/track/recording/{exact}/rating'
        assert client.get(rating_url).json() == {'recording_id': exact, 'status': 'INDIFFERENT'}
        assert client.post(rating_url, data={'status': 'LIKE'}).json()['status'] == 'LIKE'
        key = store.tracks.track_detail('remote-exact')['identity_key']
        assert store.tracks.recording_ratings({key})[key].status == 'LIKE'
        listen_url = f'/playback/local-listen/{media_id}'
        listen = {'capture': '8749ea4f-85e0-49d4-9b8a-530fc5771e7c', 'recording': RECORDING,
                  'audible': 32, 'timezone': 'America/Costa_Rica'}
        unavailable = app.state.local_music.catalog['tracks'].pop(media_id)
        assert client.post(listen_url, json=listen).status_code == 503
        app.state.local_music.catalog['tracks'][media_id] = unavailable
        assert client.post(listen_url, json={**listen, 'audible': 2}).status_code == 409
        assert client.post(listen_url, json={**listen, 'recording': OTHER_RECORDING}).status_code == 409
        assert client.post(listen_url, json=listen).status_code == 204
        assert client.post(listen_url, json=listen).status_code == 204
        assert client.post(listen_url, json={**listen, 'generated': True}).status_code == 204
        assert client.post(listen_url, json={**listen, 'capture': OTHER_RECORDING,
                                             'generated': True}).status_code == 204
        from yt_playlist.composition import playback_feedback
        while store.playback_feedback.pending():
            app.state.ctx.work.run_worker('playback_feedback', playback_feedback.drain, store)
        plays = store.history.listening_window_plays(0, 10**12)
        assert [(p['account_id'], p['identity_key'], p['generated'], p['audible_s']) for p in plays] == [
            (None, key, 0, 32), (None, key, 1, 32),
        ]
        assert store.history.play_counts_before(10**12) == {key: 1}
        assert [p['identity_key'] for p in store.history.play_events_since(0, taste_only=True)] == [key]
        assert len(listening_evidence.eligible_plays(store, 0, 10**12, quarantined=set(), radio=set())) == 1
        completion = {**listen, 'capture': OTHER_RECORDING, 'generated': True, 'completed': True}
        assert client.post(listen_url, json=completion).status_code == 409
        for _ in range(2):
            assert client.post(listen_url, json={**completion, 'audible': 175}).status_code == 204
        while store.playback_feedback.pending():
            app.state.ctx.work.run_worker('playback_feedback', playback_feedback.drain, store)
        eligible = listening_evidence.eligible_plays(store, 0, 10**12, quarantined=set(), radio=set())
        assert len(eligible) == 2
        assert eligible[-1]['weight'] == listening_evidence.GENERATED_COMPLETION_WEIGHT
        assert eligible[-1]['audible_s'] == 175
        first_sounds = client.get('/home/onboard/start')
        assert first_sounds.status_code == 200
        assert 'First sounds' in first_sounds.text
        assert 'data-onboarding-play' in first_sounds.text
        assert 'starter-track' in first_sounds.text
        response = client.post('/road_trip/recipes', data={'name': 'Local route', 'own_pct': 100,
                                                          'target_minutes': 20})
        assert response.status_code == 200
        recipe, = store.road_trip.list_road_trip_recipes()
        assert recipe['name'] == 'Local route' and recipe['own_pct'] == 100
        route = f'/road_trip/recipes/{recipe["id"]}/build'
        generated = client.post(route)
        assert 'Save playlist' in generated.text
        draft = store.road_trip.get_road_trip_draft(recipe['id'])
        assert draft['picks']
        save_url = f'/road_trip/draft/{recipe["id"]}/save'
        for _ in range(2):
            saved = client.post(save_url, data={'draft_revision': draft['revision']})
            assert 'data-generated-playlist' in saved.text
        playlist, = store.playlists.repository.list_device_playlists()
        assert playlist['title'].startswith('Road Trip: Local route')
        device = store.playlists.repository.device_playlist(playlist['id'])
        assert len(device['entries']) == len(draft['picks'])
        occurrence = device['entries'][0]
        playback = client.get(f'/playback/playlist/{device["id"]}/{occurrence["id"]}').json()['entry']
        assert playback['generated'] and playback['source'] in ('local', 'youtube')
        cluster_seed = next(row for row in client.get('/clusters/search', params={'q': 'Identified'}).json()
                            if row['kind'] == 'song')
        assert cluster_seed['keys'] == [key]
        assert client.post('/clusters/sources', json=[key]).json()[key]['recordingId'] == exact
        assert client.get('/clusters/playback', params={'key': key}).json()['entry']['source'] in ('local', 'youtube')
        response = client.post('/clusters/save', data={'name': 'Local cluster',
                                                       'central_keys': json.dumps([key])})
        assert 'data-generated-playlist' in response.text
        assert any(item['title'].startswith('Local cluster')
                   for item in store.playlists.repository.list_device_playlists())
        # Radio access comes from the listener's progression, independently of
        # whether this recording is available locally or on YouTube.
        returning_listener(store, 'radio')
        radio = client.get('/', params={'panel': 'radio', 'fragment': 1})
        assert radio.status_code == 200
        assert 'class="radio-seeds"' in radio.text
    restarted = create_app(store, dict, background_work=False)
    track = restarted.state.local_music.catalog['tracks'][media_id]
    with TestClient(restarted, base_url='http://localhost') as client:
        assert client.get(rating_url).json()['status'] == 'LIKE'
        assert f'/track/recording/{exact}' in client.get('/search/omni', params={'q': 'Identified mix'}).text
        matching_sources = client.get('/search/omni', params={'q': 'mix'}).text
        for video in ('remote-exact', 'remote-version', 'remote-unknown'):
            recording = store.tracks.track_detail(video)['recording_id']
            assert f'/track/recording/{recording}' in matching_sources
        assert track['href'] not in matching_sources
        # The shared Library uses the canonical artist row for the recording.
        artists = client.get('/artists')
        artist, = (row for row in artists.context['artists'] if row['artist'] == 'Example artist')
        artist_href = f'/artist?artist_id={artist["artist_id"]}'
        assert artist_href in artists.text
        assert not str(artist['artist_id']).startswith('local-')
        artist_page = client.get(artist_href).text
        assert 'artist-tracks-table' in artist_page
        assert 'Exact mix on YouTube' in artist_page
        album_page = client.get(track['albumHref']).text
        assert 'album-track-table' in album_page
        recording = next(row['recording_id'] for row in store.tracks.local_sources.local_playback_sources()
                         if row['local_id'] == media_id)
        assert f'/track/recording/{recording}' in album_page
        assert 'trackDetails(' in album_page and '/album/create-playlist' in album_page
        assert artist_href in album_page
        assert track['albumHref'] in client.get('/albums').text
        assert '1</strong> total plays' in artist_page
        assert 'Road Trip: Local route' in client.get('/playlists').text
        review = client.get('/library/local').text
        assert 'aria-label="Identified. Identification details for ' not in review
        assert 'aria-label="No fingerprint match. Identification details for ' in review
        assert 'Confirm this recording' not in review
        assert 'https://musicbrainz.org/recording/' + OTHER_RECORDING not in review
        assert 'Unidentified remix' in client.get('/search/omni?q=Unidentified').text
        assert client.post('/setup/local-music', data={'folder': str(music)}).status_code == 200
        wait_for_identification(restarted)
        response = client.get(track['href'])
        assert response.status_code == 200
        assert 'https://musicbrainz.org/recording/' + RECORDING in response.text
        assert track['href'] not in client.get('/track/remote-copy').text
        assert store.tracks.track_detail('remote-copy')['recording_id'] == exact
        assert client.post('/track/remote-copy/relationships', data={'action': 'unlink'}).status_code == 404
        store.tracks.edit_recording_relationships(
            'remote-copy', 'confirm_musicbrainz_recording', now=20, reference=RECORDING, candidate=None,
            expected_recording=exact)
        sources = store.tracks.musicbrainz_sources(RECORDING, WORK)
        assert [row['video_id'] for row in sources if row['same_recording']] == ['remote-exact', 'remote-copy']
        exact_source = {'media_id': track['mediaUrl'].rsplit('/', 1)[-1], 'recording_id': RECORDING}
        for video in ('remote-exact', 'remote-copy'):
            assert client.get(f'/playback/local-alternative/{video}', params=exact_source).json()['entry']
        negative_videos = (
            ('different-artist', 'Identified mix', 'Different artist', 180),
            ('cover', 'Identified mix (cover)', 'Another artist', 180),
            ('live', 'Identified mix (live)', 'Example artist', 181),
            ('remix', 'Identified mix (remix)', 'Example artist', 180),
            ('radio-edit', 'Identified mix (radio edit)', 'Example artist', 179),
            ('equal-duration', 'Unrelated song', 'Example artist', 180),
            ('misleading-tag', 'Identified mix', 'Example artist', 180),
        )
        for video, title, artist, duration in negative_videos:
            store.tracks.upsert_track(video, title, artist, '', duration)
        version_recording = store.tracks.track_detail('radio-edit')['recording_id']
        store.tracks.edit_recording_relationships('radio-edit', 'confirm_musicbrainz_recording', now=12,
            reference=OTHER_RECORDING, candidate={'scheme': 'musicbrainz', 'recording_reference': OTHER_RECORDING,
                'work_reference': WORK, 'title': 'Shared composition', 'matcher_version': 'fixture'},
            expected_recording=version_recording)
        for video in ('remote-version', 'remote-unknown', *(row[0] for row in negative_videos)):
            assert client.get(f'/playback/local-alternative/{video}', params=exact_source).json() == {'entry': None}
        response = client.get(track['mediaUrl'], headers={'Range': 'bytes=1-3'})
        assert response.status_code == 206
        assert response.headers['content-range'] == 'bytes 1-3/10'
        assert response.content == b'123'
        assert client.head(track['mediaUrl']).headers['content-length'] == '10'
        assert client.get(track['mediaUrl'], headers={'Range': 'bytes=-2'}).content == b'89'
        assert client.get(track['mediaUrl'], headers={'Range': 'bytes=99-'}).status_code == 416
        assert client.get(track['mediaUrl'], headers={'Host': 'untrusted.test'}).status_code == 400
        assert client.get('/local-audio/unknown').status_code == 404

        unknown.write_bytes(b'recognizable audio')
        client.post('/setup/local-music', data={'folder': str(music)})
        wait_for_identification(restarted)
        media_id = next(identity for identity, row in restarted.state.local_music.snapshot['files'].items()
                        if row['file'] == 'unknown.mp3')
        assert restarted.state.local_music.identity_review(media_id)['match']['recording_id'] == OTHER_RECORDING
        matched_source = next(row for row in store.tracks.local_sources.local_playback_sources()
                              if row['local_id'] == media_id)
        assert matched_source['recording_id'] == version_recording
        matched_title = store.tracks.track_detail('radio-edit')['title']
        assert f'/track/recording/{version_recording}' in client.get(
            '/search/omni', params={'q': matched_title}).text
        for identity in (track['mediaUrl'].rsplit('/', 1)[-1], media_id):
            info = store.tracks.recording_relationships(identity, local=True)
            candidate = next(row for row in info['relationships'] if row['status'] == 'candidate')
            store.tracks.edit_recording_relationships(identity, 'accept', now=20, local=True,
                                                      relationship=candidate['id'])
        copy_path = music / 'copy' / audio.name
        copy_path.parent.mkdir()
        copy_path.write_bytes(audio.read_bytes())
        client.post('/setup/local-music', data={'folder': str(music)})
        wait_for_identification(restarted)
        copy_id = next(identity for identity, row in restarted.state.local_music.snapshot['files'].items()
                       if row['file'] == 'copy/fixture.mp3')
        assert len(restarted.state.local_music.catalog['copies'][RECORDING]) == 2
        canonical_title = store.tracks.track_detail('remote-exact')['title']
        search_results = client.get('/search/omni', params={'q': canonical_title})
        songs = [row for section in search_results.context['sections'] if section['kind'] == 'songs'
                 for row in section['rows']]
        assert sum(row['song']['recording_id'] == exact for row in songs) == 1
        assert len(re.findall(rf'href="/track/recording/{exact}(?:\?[^"]*)?"',
                              client.get(artist_href).text)) == 1
        assert '1</strong> total plays' in client.get(artist_href).text
        assert client.get(f'/local-audio/{copy_id}').content == audio.read_bytes()
        copy_path.unlink()
        outside = tmp_path / 'outside.mp3'
        outside.write_bytes(b'unregistered content')
        audio.unlink()
        audio.symlink_to(outside)
        assert client.get(track['mediaUrl']).status_code == 404
        assert client.post('/setup/local-music', data={'folder': str(music)}).status_code == 200
        wait_for_scan(restarted)
        assert track['href'] not in client.get('/search/omni?q=Identified').text
        assert f'/track/recording/{exact}' in client.get('/search/omni', params={'q': canonical_title}).text
        alternative = '/playback/local-alternative/remote-exact'
        assert client.get(alternative, params=exact_source).json()['entry']['videoId'] == 'remote-exact'
        assert client.get(alternative, params={**exact_source, 'resume': True}).json()['entry'] is None


def test_identification_publishes_finished_tracks_and_resumes_after_cooldown(store, tmp_path, monkeypatch):
    first = tmp_path / 'first.mp3'
    second = tmp_path / 'second.mp3'
    first.write_bytes(b'first')
    second.write_bytes(b'second')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    acoustic_matches(store, monkeypatch, {b'first': RECORDING, b'second': OTHER_RECORDING})
    now = 10000
    calls = []

    def recording_details(reference, **_):
        calls.append(reference)
        if reference == OTHER_RECORDING:
            raise IntegrationUnavailable('musicbrainz', 'Fixture cooldown', now + 3600)
        return {'id': reference, 'title': 'First', 'length': 180000, 'artist-credit': [{'name': 'Artist'}]}

    monkeypatch.setattr(musicbrainz, 'recording_details', recording_details)
    app = create_app(store, dict, background_work=False, now_fn=lambda: now)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_until(lambda: bool(app.state.local_music.snapshot.get('identity_retry')))
        assert calls == [RECORDING, OTHER_RECORDING]
        assert {row['title']: bool(row['identification']) for row in app.state.local_music.catalog['tracks'].values()} == {
            'First': True, 'second': False,
        }
        assert client.get('/local-audio/' + next(identity for identity, row in
                          app.state.local_music.snapshot['files'].items() if row['file'] == second.name)).content == b'second'
        assert 'Fixture cooldown' not in client.get('/library/local').text

    def recovered(reference, **_):
        calls.append(reference)
        return {'id': reference, 'title': 'Second', 'length': 180000, 'artist-credit': [{'name': 'Artist'}]}

    monkeypatch.setattr(musicbrainz, 'recording_details', recovered)
    restarted = create_app(store, dict, background_work=False, now_fn=lambda: now)
    with TestClient(restarted, base_url='http://localhost'):
        assert retry_scheduled(restarted.state.local_music)
        assert calls == [RECORDING, OTHER_RECORDING]

    restarted = create_app(store, dict, background_work=False, now_fn=lambda: now + 3601)
    with TestClient(restarted, base_url='http://localhost'):
        wait_for_identification(restarted)
        assert calls == [RECORDING, OTHER_RECORDING, OTHER_RECORDING]
        assert {row['title'] for row in restarted.state.local_music.catalog['tracks'].values()} == {'First', 'Second'}
        assert 'identity_retry' not in restarted.state.local_music.snapshot


def test_first_musicbrainz_outage_keeps_acoustid_discovery_and_review_working(store, tmp_path, monkeypatch):
    for name in ('first', 'ambiguous', 'third'):
        (tmp_path / f'{name}.mp3').write_bytes(name.encode())
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    acoustic_matches(store, monkeypatch, {})
    acoustic_calls = []
    musicbrainz_calls = []
    now = 10000

    def acoustics(encoded, *_args, **_kwargs):
        acoustic_calls.append(encoded)
        first = FingerprintMatch(RECORDING, WORK, .99, 'First', 'Artist', 180)
        second = FingerprintMatch(OTHER_RECORDING, WORK, .98, 'Second', 'Artist', 180)
        return {b'first': (first,), b'ambiguous': (first, second), b'third': ()}[encoded]

    def details(reference, **_):
        musicbrainz_calls.append(reference)
        if len(musicbrainz_calls) == 1:
            raise IntegrationUnavailable('musicbrainz', 'Fixture cooldown', now + 3600)
        return {'id': reference, 'title': 'First' if reference == RECORDING else 'Second',
                'length': 180000, 'artist-credit': [{'name': 'Artist'}]}

    monkeypatch.setattr(acoustid, 'lookup', acoustics)
    monkeypatch.setattr(musicbrainz, 'recording_details', details)
    app = create_app(store, dict, background_work=False, now_fn=lambda: now)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_until(lambda: app.state.local_music.identification_progress is None
                   and any(candidate.get('metadata_retry_at') == now + 3600
                           for row in app.state.local_music.snapshot['files'].values()
                           for candidate in row.get('identity_evidence', {}).get('candidates', ())))
        assert set(acoustic_calls) == {b'first', b'ambiguous', b'third'}
        assert musicbrainz_calls == [RECORDING, OTHER_RECORDING, RECORDING]
        assert 'identity_retry' not in app.state.local_music.snapshot
        page = client.get('/library/local').text
        assert all(reason in page for reason in ('Identified', 'Recording match needs review',
                                                  'No fingerprint match'))
        rows = {row['file']: identity for identity, row in app.state.local_music.snapshot['files'].items()}
        assert client.get(f"/library/local/{rows['third.mp3']}/review").status_code == 200
        ambiguous = rows['ambiguous.mp3']
        route = f'/library/local/{ambiguous}/review'
        panel = client.get(route).text
        assert 'One recording to review' in panel and 'Confirm recording' in panel
        token = app.state.local_music.identity_review(ambiguous)['token']
        action = f'/track/{ambiguous}/recording-review'
        response = client.post(f'{action}/confirm', data={'recording': RECORDING, 'token': token})
        assert 'This recording changed' in response.text
        assert app.state.local_music.identity_review(ambiguous)['match'] is None
        assert 'This recording changed' in client.post(f'{action}/reject', data={
            'recording': OTHER_RECORDING, 'token': 'outdated',
        }).text
        assert client.get(f'/local-audio/{ambiguous}').content == b'ambiguous'

    restarted = create_app(store, dict, background_work=False, now_fn=lambda: now + 3601)
    with TestClient(restarted, base_url='http://localhost') as client:
        wait_for_identification(restarted)
        music = restarted.state.local_music
        assert set(acoustic_calls) == {b'first', b'ambiguous', b'third'}
        assert musicbrainz_calls == [RECORDING, OTHER_RECORDING, RECORDING, RECORDING]
        assert set(music.catalog['tracks']) == set(rows.values())
        assert music.catalog['tracks'][rows['third.mp3']]['identification'] is None
        assert music.identity_review(ambiguous)['match'] is None
        assert 'Confirm recording' in client.get(route).text
        token = music.identity_review(ambiguous)['token']
        client.post(f'{action}/confirm', data={'recording': OTHER_RECORDING, 'token': token})
        wait_for_identification(restarted)
        assert music.identity_review(ambiguous)['match']['matcher'] == 'musicbrainz-confirmed-v1'
        token = music.identity_review(ambiguous)['token']
        assert 'Match rejected' in client.post(f'{action}/unlink', data={
            'recording': OTHER_RECORDING, 'token': token,
        }).text
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_scan(restarted)
        wait_for_identification(restarted)
        assert music.identity_review(ambiguous)['match'] is None
        token = music.identity_review(ambiguous)['token']
        assert 'Identified' in client.post(f'{action}/undo', data={'token': token}).text
        assert music.identity_review(ambiguous)['match']['recording_id'] == OTHER_RECORDING


@pytest.mark.parametrize('provider', ['acoustid', 'musicbrainz'])
@pytest.mark.parametrize('failure', ['cooldown', 'nonfinite', 'unexpected'])
def test_identification_recovers_automatically_after_a_long_outage(store, tmp_path, monkeypatch, provider, failure):
    (tmp_path / 'track.mp3').write_bytes(b'fixture')
    # Advance real timer deadlines quickly; still exercise the actual timer and
    # background worker rather than asking a user action to restart identification.
    monkeypatch.setattr(local_music, 'LOOKUP_RETRY_SECONDS', .02)
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    acoustic_matches(store, monkeypatch, {b'fixture': RECORDING})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Recovered', 'length': 180000, 'artist-credit': [{'name': 'Artist'}],
    })
    target, method = (acoustid, 'lookup') if provider == 'acoustid' else (musicbrainz, 'recording_details')
    recovered = getattr(target, method)
    calls = []

    def unavailable(*args, **kwargs):
        calls.append(1)
        if len(calls) <= 5:  # More failures than the former three-retry budget.
            if failure == 'unexpected':
                raise TimeoutError('Fixture timeout')
            raise IntegrationUnavailable(provider, 'Fixture cooldown', float('inf') if failure == 'nonfinite' else 0)
        return recovered(*args, **kwargs)

    monkeypatch.setattr(target, method, unavailable)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_identification(app)
        music = app.state.local_music
        assert len(calls) == 6
        assert [row['title'] for row in music.catalog['tracks'].values()] == ['Recovered']
        assert 'identity_retry' not in music.snapshot
        page = client.get('/library/local').text
        assert 'Identified' in page and 'Fixture cooldown' not in page and 'Fixture timeout' not in page


@pytest.mark.parametrize('provider', ['acoustid', 'musicbrainz'])
def test_identification_retry_deadlines_survive_repeated_outages_and_restart(store, tmp_path, monkeypatch, provider):
    (tmp_path / 'track.mp3').write_bytes(b'fixture')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    acoustic_matches(store, monkeypatch, {b'fixture': RECORDING})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Recovered', 'length': 180000, 'artist-credit': [{'name': 'Artist'}],
    })
    target, method = (acoustid, 'lookup') if provider == 'acoustid' else (musicbrainz, 'recording_details')
    recovered = getattr(target, method)
    now, calls = [10000.], []

    def unavailable(*_, **__):
        calls.append(now[0])
        raise IntegrationUnavailable(provider, 'Fixture cooldown', now[0] + 600)

    monkeypatch.setattr(target, method, unavailable)
    for attempt in range(5):
        app = create_app(store, dict, background_work=False, now_fn=lambda: now[0])
        with TestClient(app, base_url='http://localhost') as client:
            if attempt == 0:
                client.post('/setup/local-music', data={'folder': str(tmp_path)})
            music = app.state.local_music

            def deferred():
                with music.lock:
                    if (music.progress is not None or music._identification_active
                            or music.identification_progress is not None):
                        return False
                return music.snapshot.get('identity_retry') == {provider: {'at': now[0] + 600}}

            wait_until(deferred)
            assert len(calls) == attempt + 1
            assert retry_scheduled(music)
            media = next(iter(music.snapshot['files']))
            assert music.identity_review(media)['reason'] == f'{provider}_deferred'
            assert music.identity_review(media)['can_retry']
            panel = client.get(f'/library/local/{media}/review').text
            assert 'Identification will resume automatically' in panel
            assert 'Retry identification' not in panel
            assert client.get(f'/local-audio/{media}').content == b'fixture'
        now[0] += 600

    # A restart before the saved deadline must not bypass the provider cooldown.
    now[0] -= 1
    early = create_app(store, dict, background_work=False, now_fn=lambda: now[0])
    with TestClient(early, base_url='http://localhost'):
        assert len(calls) == 5
        assert early.state.local_music.snapshot['identity_retry'] == {provider: {'at': now[0] + 1}}
        assert retry_scheduled(early.state.local_music)

    monkeypatch.setattr(target, method, recovered)
    now[0] += 2
    restarted = create_app(store, dict, background_work=False, now_fn=lambda: now[0])
    with TestClient(restarted, base_url='http://localhost'):
        wait_for_identification(restarted)
        assert [row['title'] for row in restarted.state.local_music.catalog['tracks'].values()] == ['Recovered']
        assert 'identity_retry' not in restarted.state.local_music.snapshot


@pytest.mark.parametrize('provider', ['acoustid', 'musicbrainz'])
def test_identification_recovers_an_installed_exhausted_retry_checkpoint(store, tmp_path, monkeypatch, provider):
    (tmp_path / 'track.mp3').write_bytes(b'fixture')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    acoustic_matches(store, monkeypatch, {b'fixture': RECORDING})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Recovered', 'length': 180000, 'artist-credit': [{'name': 'Artist'}],
    })
    target, method = (acoustid, 'lookup') if provider == 'acoustid' else (musicbrainz, 'recording_details')
    recovered = getattr(target, method)

    def unavailable(*_, **__):
        raise IntegrationUnavailable(provider, 'Fixture cooldown', 20000.)

    monkeypatch.setattr(target, method, unavailable)
    app = create_app(store, dict, background_work=False, now_fn=lambda: 10000.)
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        music = app.state.local_music
        wait_until(lambda: bool(music.snapshot.get('identity_retry')))
        with music.lock:
            snapshot = {**music.snapshot, 'identity_retry': {provider: {'at': None, 'retries': 0}}}
        media = next(iter(snapshot['files']))
    install_old_local_registry(store, snapshot)

    monkeypatch.setattr(target, method, recovered)
    restarted = create_app(store, dict, background_work=False, now_fn=lambda: 10000.)
    with TestClient(restarted, base_url='http://localhost'):
        wait_for_identification(restarted)
        assert list(restarted.state.local_music.catalog['tracks']) == [media]
        assert restarted.state.local_music.identity_review(media)['match']['title'] == 'Recovered'
        assert 'identity_retry' not in restarted.state.local_music.snapshot


def test_unnumbered_download_title_is_clean_in_local_table_and_metadata(store, tmp_path):
    download = 'Lay Back [I_NKwXgm738]'
    install_old_local_registry(store, {
        'folders': {str(tmp_path): {'indexed': 1, 'unreadable_files': []}},
        'files': {'local-download': {
            'root': str(tmp_path), 'file': f'{download}.wav', 'title': download,
            'duration': 180, 'revision': [0, 0, 0, 0, 0],
        }},
    })
    recording = store.tracks.recording_for_source('local-download')
    store.conn.execute('UPDATE recordings SET title=? WHERE id=?', (download, recording))
    store.conn.commit()
    app = create_app(store, dict, background_work=False)

    with TestClient(app, base_url='http://localhost') as client:
        page = client.get('/library/local').text
        assert '>Lay Back<' in page
        metadata = client.get('/songs/metadata', params={'local_id': 'local-download'}).json()['metadata']
        assert metadata['title'] == metadata['orig_title'] == 'Lay Back'
        assert 'id="local-status-local-download"' in client.get(
            '/library/local', params={'q': 'I_NKwXgm738'}).text
        assert app.state.local_music.edit_metadata('local-download', {'title': 'My edit'})
        assert '>My edit<' in client.get('/library/local').text
        assert client.get('/songs/metadata', params={'local_id': 'local-download'}).json()['metadata']['title'] == 'My edit'
    assert app.state.local_music.snapshot['files']['local-download']['file'] == f'{download}.wav'


def test_thumbnail_templates_compile_with_the_application_environment(store):
    app = create_app(store, dict, background_work=False)
    env = app.state.ctx.templates.env
    thumbnail_templates = [name for name in env.list_templates()
                           if '_partials/thumbnails.html' in env.loader.get_source(env, name)[0]]
    assert '_partials/local_tracks.html' in thumbnail_templates
    for name in thumbnail_templates:
        env.get_template(name)


def test_local_tracks_search_sort_pagination_and_metadata_use_the_registered_inventory(store, tmp_path):
    first = tmp_path / 'First folder'
    second = tmp_path / 'Second folder'
    first.mkdir()
    second.mkdir()
    files = {}
    for i in range(203):
        root = first if i < 200 else second
        identity = f'local-{i}'
        files[identity] = dict(root=str(root), file=f'file-{i:03}.wav', title=f'Track {i:03}', duration=i,
                               artist='Artist', album='Release', revision=[0, 0, 0, 0, 0])
    files['local-201']['file'] = 'Live recordings/file-201.wav'
    download = '07 - Track 201 (Remix) [Abcdef12-_X]'
    files['local-201'].update(title=download, file=f'Live recordings/{download}.wav',
                              original_tags={'container': {'date': '2004-01-23', 'genre': 'House'}})
    files['local-202']['identification'] = {'recording_id': RECORDING, 'title': 'Track 202', 'artist': 'Artist',
                                           'matcher': 'musicbrainz-confirmed-v1'}
    # Background verification checks registered file revisions. Keep the
    # identified source real so a missing fixture cannot turn it unavailable.
    for row in files.values():
        path = Path(row['root']) / row['file']
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'fixture audio')
        row['revision'] = local_music.file_revision(path.stat())
    install_old_local_registry(store, {
        'folders': {str(first): {'indexed': 200, 'unreadable_files': []},
                    str(second): {'indexed': 3, 'unreadable_files': []}}, 'files': files,
    })
    app = create_app(store, dict, background_work=False)

    def ids(html):
        entries = re.findall(r"data-mixed-tracks='([^']+)'", html)
        return [json.loads(entry)[0]['localId'] for entry in entries]

    with TestClient(app, base_url='http://localhost') as client:
        first_response = client.get('/library/local')
        assert first_response.status_code == 200, first_response.text
        first_page = first_response.text
        assert ids(first_page) == [f'local-{i}' for i in range(100)]
        assert 'Page 1 of 3' in first_page and 'Next' in first_page
        page_two = client.get('/library/local', params={'page': 2}).text
        assert ids(page_two) == [f'local-{i}' for i in range(100, 200)]
        assert 'Page 2 of 3' in page_two and 'Previous' in page_two and 'Next' in page_two
        page_three = client.get('/library/local', params={'page': 3}).text
        assert ids(page_three) == ['local-200', 'local-201', 'local-202']
        assert 'Page 3 of 3' in page_three and 'Previous' in page_three
        descending = client.get('/library/local', params={'sort': 'duration', 'direction': 'desc'}).text
        assert ids(descending) == [f'local-{i}' for i in range(202, 102, -1)]
        matches = client.get('/library/local', params={'q': 'second folder artist', 'status': 'unidentified'}).text
        assert ids(matches) == ['local-200', 'local-201']
        folder_match = client.get('/library/local', params={'q': 'live recordings'}).text
        assert ids(folder_match) == ['local-201']
        assert f'title="{second}/Live recordings/{download}.wav"' in folder_match
        assert 'Second folder/Live recordings' in folder_match
        assert '>Track 201 (Remix)<' in folder_match
        original = client.get('/songs/metadata', params={'local_id': 'local-201'}).json()['metadata']
        assert original['orig_title'] == 'Track 201 (Remix)'
        assert (original['orig_genre'], original['orig_year']) == ('House', '2004')
        identified = client.get('/library/local', params={'status': 'identified'}).text
        assert ids(identified) == ['local-202']
        assert ids(client.get('/library/local', params={'q': 'Abcdef12-_X'}).text) == ['local-201']
        for identity in ('local-199', 'local-202'):
            endpoint = '/songs/metadata'
            initial = client.get(endpoint, params={'local_id': identity}).json()['metadata']
            assert initial['title'] == initial['orig_title'] and initial['album'] == 'Release'
            data = {'title': 'Renamed ' + identity, 'artist': 'Other artist', 'album': 'Other release'}
            edit = {'song': {'local_id': identity}, **data}
            assert client.post(endpoint, json=edit, headers={'Origin': 'https://other.test'}).status_code == 403
            assert client.post(endpoint, json=edit).status_code == 200
            saved = client.get(endpoint, params={'local_id': identity}).json()['metadata']
            assert {field: saved[field] for field in data} == data, {
                'published': app.state.local_music.snapshot['files'][identity],
                'stored': store.tracks.load_local_music(20)['files'][identity],
            }
            assert saved['orig_album'] == 'Release'
            assert ids(client.get('/library/local', params={'q': data['title']}).text) == [identity]
        assert app.state.local_music.catalog['tracks']['local-202']['entry']['title'] == 'Renamed local-202'
        assert app.state.local_music.catalog['tracks']['local-202']['recordingReference'] == RECORDING
        assert app.state.local_music.catalog['tracks']['local-199']['identification'] is None

    restarted = create_app(store, dict, background_work=False)
    assert restarted.state.local_music.metadata('local-199')['title'] == 'Renamed local-199'
    assert restarted.state.local_music.metadata('local-202')['album'] == 'Other release'


@pytest.mark.parametrize('already_shared', [False, True])
def test_video_review_moves_only_the_explicitly_verified_source(store, tmp_path, monkeypatch, already_shared):
    (tmp_path / 'studio.wav').write_bytes(b'studio fixture')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Song', 'length': 180000, 'artist-credit': [{'name': 'Artist'}],
    })
    monkeypatch.setattr(musicbrainz, 'recording_reference_and_work',
                        lambda reference, **_: (reference, None))
    acoustic_matches(store, monkeypatch, {b'studio fixture': RECORDING})

    # Keep this explicit-review test independent of automatic metadata matching:
    # the upload lengths contradict the local file until the user verifies them.
    first = store.tracks.upsert_track('first', 'Song', 'Artist', 'Studio single', 185, 1)
    second = store.tracks.upsert_track('second', 'Song (live)' if already_shared else 'Song',
                                       'Artist', 'Concert' if already_shared else 'Album', 185, 1)
    first_recording = store.tracks.track_detail('first')['recording_id']
    second_recording = store.tracks.track_detail('second')['recording_id']
    assert first_recording != second_recording
    if already_shared:
        store.tracks.associate_youtube_item('second', first_recording, source='test',
                                           evidence={'mistaken_association': True}, now=1)
    account = store.accounts.upsert_account('Main', None, True)
    playlist = store.playlists.upsert_playlist(account, 'PL-sources', 'Sources', 2, '', 1)
    store.playlists.set_playlist_tracks(playlist, [first, second])

    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(tmp_path)}).status_code == 200
        wait_for_identification(app)
        media, = app.state.local_music.catalog['tracks']
        params = {'media_id': media, 'recording_id': RECORDING}

        def alternative(video):
            return client.get(f'/playback/local-alternative/{video}', params=params).json()['entry']

        def confirm(video, reference, review=0):
            store.tracks.edit_recording_relationships(
                video, 'confirm_musicbrainz_recording', now=20, reference=reference, candidate=None,
                expected_recording=store.tracks.recording_for_source(video), expected_review=review)

        def current_review():
            return store.tracks.recording_relationships('second')['recording_review']['id']

        def change_review(action, review):
            store.tracks.edit_recording_relationships(
                'second', action, now=20, expected_recording=store.tracks.recording_for_source('second'),
                expected_review=review)

        confirm('first', RECORDING)
        assert alternative('first')['source'] == 'local'
        assert alternative('second') is None
        confirm('second', RECORDING)
        assert alternative('second')['source'] == 'local'
        assert store.tracks.track_detail('second')['recording_id'] == first_recording
        initial_review = current_review()

        if not already_shared:
            change_review('unlink_musicbrainz_recording', initial_review)
            assert alternative('second') is None
            assert store.tracks.track_detail('second')['recording_id'] == second_recording
            change_review('undo_musicbrainz_recording', current_review())
            assert current_review() == initial_review
            assert alternative('second')['source'] == 'local'

        confirm('second', OTHER_RECORDING, initial_review)
        assert alternative('second') is None
        assert alternative('first')['source'] == 'local'
        assert store.tracks.track_detail('second')['recording_id'] == second_recording
        assert store.tracks.recording_relationships('first')['musicbrainz_recordings'] == {RECORDING}
        assert store.tracks.recording_relationships('second')['musicbrainz_recordings'] == {OTHER_RECORDING}
        assert store.playlists.get_playlist_track_ids(playlist) == [first, second]

        change_review('undo_musicbrainz_recording', current_review())
        assert store.tracks.track_detail('second')['recording_id'] == first_recording
        assert alternative('second')['source'] == 'local'
        if not already_shared:
            change_review('undo_musicbrainz_recording', current_review())
            assert store.tracks.track_detail('second')['recording_id'] == second_recording
            assert alternative('second') is None


def test_video_recording_correction_preserves_pins_and_listening_across_restart(store, tmp_path, monkeypatch):
    (tmp_path / 'studio.wav').write_bytes(b'studio audio')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Studio recording', 'length': 180000, 'artist-credit': [{'name': 'Artist'}],
        'relations': [{'type-id': musicbrainz.PERFORMANCE_RELATION, 'direction': 'forward',
                       'work': {'id': WORK, 'title': 'Studio composition'}}],
    })
    acoustic_matches(store, monkeypatch, {b'studio audio': RECORDING})

    def exact_lookup(reference, **_):
        if reference != OTHER_RECORDING:
            raise IntegrationUnavailable('musicbrainz', 'Fixture cooldown', 1000)
        return reference, {'recording_reference': reference, 'work_reference': WORK,
                           'title': 'Studio composition', 'matcher_version': 'fixture'}

    monkeypatch.setattr(musicbrainz, 'recording_reference_and_work', exact_lookup)
    account = store.accounts.upsert_account('Main', None, True)
    entry = store.tracks.upsert_track('video', 'Song (live)', 'Artist', '', 180, 1)
    playlist = store.playlists.upsert_playlist(account, 'PL-live', 'Live set', 1, 'fixture', 1.0)
    store.playlists.set_playlist_tracks(playlist, [entry])
    app = create_app(store, dict, background_work=False)

    def current_review():
        return store.tracks.recording_relationships('video')['recording_review']['id']

    def update(action, review, *, reference=None, candidate=None):
        store.tracks.edit_recording_relationships(
            'video', action, now=20, reference=reference, candidate=candidate,
            expected_recording=store.tracks.recording_for_source('video'), expected_review=review)

    def retained_listening():
        return [(row['id'], row['local_recording_reference'], row['local_entry_id'],
                 row['audible_s'], row['generated'])
                for row in store.history.listening_window_plays(0, 10**12)]

    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_identification(app)
        media, = app.state.local_music.snapshot['files']
        saved_match = app.state.local_music.snapshot['files'][media]['identification']
        assert saved_match['verified'] is True
        assert saved_match['matcher'] == local_identification.MATCHER_VERSION
        local_recording_id = app.state.local_music.catalog['tracks'][media]['recordingId']
        assert client.post(f'/track/recording/{local_recording_id}/rating', data={'status': 'LIKE'}).status_code == 200
        assert client.post(f'/playback/local-listen/{media}', json={
            'capture': '8749ea4f-85e0-49d4-9b8a-530fc5771e7c', 'recording': RECORDING, 'audible': 32,
        }).status_code == 204
        from yt_playlist.composition import playback_feedback
        while store.playback_feedback.pending():
            app.state.ctx.work.run_worker('playback_feedback', playback_feedback.drain, store)
        listening = retained_listening()
        assert len(listening) == 1
        params = {'media_id': media, 'recording_id': RECORDING}
        alternative = '/playback/local-alternative/video'
        assert not store.tracks.recording_relationships('video')['recording_review']
        assert client.get(alternative, params=params).json() == {'entry': None}
        update('confirm_musicbrainz_recording', 0, reference=RECORDING)
        assert store.tracks.recording_relationships('video')['recording_review']['value'] == RECORDING
        assert client.get(alternative, params=params).json()['entry']['source'] == 'local'
        detail = client.get('/track/video')
        linked_video = next(row for row in detail.context['variant_tracks'] if row['video_id'] == 'video')
        unlink = f'/track/recording/{linked_video["recording_id"]}/source/{entry}/unlink'
        response = client.post(unlink, data={'token': linked_video['source_link']['token']},
                               headers={'HX-Request': 'true'})
        assert response.status_code == 200
        assert client.get(alternative, params=params).json() == {'entry': None}
        assert app.state.local_music.snapshot['files'][media]['identification'] == saved_match
        unlinked_video = next(row for row in response.context['variant_tracks'] if row['video_id'] == 'video')
        undo = f'/track/recording/{unlinked_video["recording_id"]}/source/{entry}/undo'
        assert client.post(undo, data={'token': unlinked_video['source_link']['token']},
                           headers={'HX-Request': 'true'}).status_code == 200
        assert client.get(alternative, params=params).json()['entry']['source'] == 'local'
        wrong_review = current_review()
        recording = store.tracks.track_detail('video')['recording_id']
        saved = client.post('/api/music/playlists', json={'name': 'Pinned video',
            'tracks': [{'track_id': recording, 'source_id': entry}]}).json()
        assert saved['status'] == 'confirmed'
        saved_id = saved['playlist_id']
        pinned = store.playlists.repository.device_playlist(saved_id)['entries'][0]
        _, candidate = exact_lookup(OTHER_RECORDING)
        update('confirm_musicbrainz_recording', wrong_review, reference=OTHER_RECORDING, candidate=candidate)
        assert store.tracks.recording_relationships('video')['recording_review']['value'] == OTHER_RECORDING
        suggestion, = store.tracks.recording_relationships('video')['relationships']
        assert suggestion['status'] == 'candidate' and suggestion['evidence']['recording_reference'] == OTHER_RECORDING
        assert client.get(alternative, params=params).json() == {'entry': None}
        with pytest.raises(ValueError, match='recording review changed'):
            update('unlink_musicbrainz_recording', wrong_review)
        assert current_review() != wrong_review

    monkeypatch.setattr(local_identification, 'MATCHER_VERSION', 'acoustid-musicbrainz-next')
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert app.state.local_music.catalog['tracks'][media]['identification'] == saved_match
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_scan(app)
        assert client.get(alternative, params=params).json() == {'entry': None}
        # #1889 removed the Track relationship editor; #1906 reserves the
        # displayed MusicBrainz ID for an identified local source. The retained
        # Video correction still controls substitute eligibility below.
        detail = client.get('/track/video')
        assert detail.status_code == 200
        assert OTHER_RECORDING not in detail.text
        assert '/relationships' not in detail.text
        assert client.post('/track/video/relationships', data={'action': 'unlink'}).status_code == 404
        corrected_review = current_review()
        update('unlink_musicbrainz_recording', corrected_review)
        assert store.tracks.recording_relationships('video')['recording_review']['disposition'] == 'unlinked'
        assert not store.tracks.recording_relationships('video')['relationships']
        assert client.get(alternative, params=params).json() == {'entry': None}
        removal = current_review()
        update('undo_musicbrainz_recording', removal)
        assert OTHER_RECORDING not in client.get('/track/video').text
        assert client.get(alternative, params=params).json() == {'entry': None}
        with pytest.raises(ValueError, match='recording review changed'):
            update('undo_musicbrainz_recording', removal)
        update('undo_musicbrainz_recording', corrected_review)
        assert RECORDING in client.get('/track/video').text
        suggestion, = store.tracks.recording_relationships('video')['relationships']
        assert suggestion['status'] == 'candidate' and suggestion['evidence']['recording_reference'] == RECORDING
        assert client.get(alternative, params=params).json()['entry']['source'] == 'local'
        assert store.playlists.get_playlist_track_ids(playlist) == [entry]
        assert store.playlists.repository.device_playlist(saved_id)['entries'][0] == pinned
        assert client.get(f'/playback/playlist/{saved_id}/{pinned["id"]}').json()['entry']['videoId'] == 'video'
        current_local_recording = store.tracks.recording_for_source(media)
        assert client.get(f'/track/recording/{current_local_recording}/rating').json()['status'] == 'LIKE'
        assert retained_listening() == listening

        linked = next(row for row in client.get('/track/video').context['variant_tracks']
                      if row['video_id'] == 'video')
        endpoint = f'/track/recording/{linked["recording_id"]}/source/{entry}/unlink'
        for _ in range(2):
            assert client.post(endpoint, data={'token': linked['source_link']['token']},
                               headers={'HX-Request': 'true'}).status_code == 200
        assert client.get(alternative, params=params).json() == {'entry': None}

    restarted = create_app(store, dict, background_work=False)
    with TestClient(restarted, base_url='http://localhost') as client:
        client.post('/setup/local-music', data={'folder': str(tmp_path)})
        wait_for_scan(restarted)
        assert client.get(alternative, params=params).json() == {'entry': None}
        youtube_source = next(row for row in client.get('/track/video').context['variant_tracks']
                      if row['video_id'] == 'video')
        assert youtube_source['source_link']['action'] == 'undo'
        endpoint = f'/track/recording/{youtube_source["recording_id"]}/source/{entry}/undo'
        assert client.post(endpoint, data={'token': youtube_source['source_link']['token']},
                           headers={'HX-Request': 'true'}).status_code == 200
        assert client.get(alternative, params=params).json()['entry']['source'] == 'local'
        assert restarted.state.local_music.snapshot['files'][media]['identification'] == saved_match
        assert store.playlists.get_playlist_track_ids(playlist) == [entry]
        assert store.playlists.repository.device_playlist(saved_id)['entries'][0] == pinned
        current_local_recording = store.tracks.recording_for_source(media)
        assert client.get(f'/track/recording/{current_local_recording}/rating').json()['status'] == 'LIKE'
        assert retained_listening() == listening


def test_restart_upgrades_manual_matches_and_retains_negative_decisions(store, tmp_path, monkeypatch):
    tagged_match = {'recording_id': RECORDING, 'matcher': 'musicbrainz-tag-v1',
                    'title': 'Recording', 'artist': 'Artist', 'duration': 180, 'musicbrainz_duration': 180}
    files = {}
    for name in ('automatic', 'removed', 'confirmed', 'old-acoustid', 'unverified'):
        path = tmp_path / f'{name}.mp3'
        path.write_bytes(b'fixture audio')
        files[f'local-{name}'] = {'file': path.name, 'title': 'Recording', 'duration': 180,
                                 'revision': local_music.file_revision(path.stat())}
    files['local-automatic']['identification'] = tagged_match
    files['local-automatic']['suggestions'] = [tagged_match]
    files['local-confirmed']['identification'] = {**tagged_match, 'matcher': 'musicbrainz-confirmed-v1'}
    files['local-old-acoustid']['identification'] = {
        **tagged_match, 'recording_id': OTHER_RECORDING, 'matcher': 'acoustid-musicbrainz-v1',
    }
    files['local-unverified'].update(identity_checked=True, identification={
        **tagged_match, 'recording_id': WORK, 'matcher': 'acoustid-musicbrainz-v1', 'verified': False,
    })
    files['local-removed'].update(rejected_recordings=[RECORDING], recording_reviews=[{
        'id': 'removal', 'action': 'unlink', 'recording_id': RECORDING, 'previous_match': tagged_match,
    }])
    install_old_local_registry(store, {
        'folder': str(tmp_path), 'configured_at': 100, 'indexed': len(files), 'files': files,
        'identification_confirmations': {'local-removed': {'recording': OTHER_RECORDING}},
        'identification_remaining': {'files': ['local-automatic', 'local-removed']},
    })
    acoustic_matches(store, monkeypatch, {b'fixture audio': RECORDING})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'length': 180000, 'title': 'Recording', 'artist-credit': [{'name': 'Artist'}],
    })
    monkeypatch.setattr(local_identification, 'MATCHER_VERSION', 'acoustid-musicbrainz-next')
    app = create_app(store, dict, background_work=False)
    assert {identity for identity, row in app.state.local_music.catalog['tracks'].items() if row['identification']} == {
        'local-confirmed', 'local-old-acoustid',
    }
    store.tracks.upsert_track('unverified-video', 'Video', 'Artist', '', 180, 1)

    def unavailable(*args, **kwargs):
        raise IntegrationUnavailable('musicbrainz', 'Fixture cooldown', 1000)

    monkeypatch.setattr(musicbrainz, 'recording_reference_and_work', unavailable)
    with TestClient(app, base_url='http://localhost') as client:
        wait_for_identification(app)
        assert {row['local_id'] for row in store.tracks.local_sources.local_playback_sources()} == set(files)
        persisted = store.tracks.load_local_music(100)
        assert set(persisted).isdisjoint({'folder', 'identification_remaining', 'identification_confirmations'})
        assert list(persisted['folders']) == [str(tmp_path)]
        assert persisted['configured_at'] == 100
        assert 'MusicBrainz ID from file tags' not in client.get('/library/local').text
        assert client.get('/local-audio/local-automatic').content == b'fixture audio'
        assert {identity for identity, row in app.state.local_music.catalog['tracks'].items() if row['identification']} == {
            'local-automatic', 'local-confirmed', 'local-old-acoustid',
        }
        upgraded = persisted['files']
        assert upgraded['local-automatic']['identification']['matcher'] == 'acoustid-musicbrainz-next'
        for identity in ('local-automatic', 'local-confirmed', 'local-old-acoustid'):
            assert upgraded[identity]['identification']['verified'] is True
        assert upgraded['local-unverified']['identification']['verified'] is False
        assert not store.tracks.recording_relationships('unverified-video')['recording_review']
        store.tracks.edit_recording_relationships(
            'unverified-video', 'confirm_musicbrainz_recording', now=20, reference=OTHER_RECORDING,
            candidate=None, expected_recording=store.tracks.recording_for_source('unverified-video'),
            expected_review=0)
        review = store.tracks.recording_relationships('unverified-video')['recording_review']
        assert review['disposition'] == 'confirmed' and review['value'] == OTHER_RECORDING
        source = client.get('/playback/local-alternative/unverified-video', params={
            'media_id': 'local-old-acoustid', 'recording_id': OTHER_RECORDING,
        }).json()['entry']
        assert source['source'] == 'local'
        row = app.state.local_music.snapshot['files']['local-removed']
        assert row['rejected_recordings'] == [RECORDING]
        assert set(row).isdisjoint({'recording_reviews', 'identification', 'suggestions'})


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires FFmpeg audio tools')
@pytest.mark.parametrize('tool', ['ffprobe', 'ffmpeg'])
def test_rescan_keeps_confirmed_recording_when_audio_inspection_times_out(store, tmp_path, monkeypatch, tool):
    from yt_playlist.repos.local_sources import registered_sources

    track = tmp_path / 'track.wav'
    with wave.open(str(track), 'wb') as audio:
        audio.setparams((1, 2, 8000, 8000, 'NONE', ''))
        audio.writeframes(bytes(16000))
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'length': 1000, 'title': 'Track', 'artist-credit': [{'name': 'Artist'}],
    })
    acoustic_matches(store, monkeypatch, {track.read_bytes(): RECORDING})
    app = create_app(store, dict, background_work=False)
    music = app.state.local_music
    data = {'folder': str(tmp_path)}

    def published_source(identity):
        row = registered_sources(store.conn)[identity]
        return row['id'], row['recording_id'], row['library_origin'], row['available']

    with TestClient(app, base_url='http://localhost') as client:
        client.post('/setup/local-music', data=data)
        wait_for_identification(app)
        media_id, = music.snapshot['files']
        media_url = f'/local-audio/{media_id}'
        source = published_source(media_id)
        assert source[-2:] == ('local_music', 1)
        assert client.get(media_url).status_code == 200

        revision = track.stat()
        os.utime(track, ns=(revision.st_atime_ns, revision.st_mtime_ns + 1_000_000_000))
        shutil.copyfile(track, tmp_path / 'another.wav')
        run = subprocess.run

        def probe_timeout(command, **options):
            input_file = command[command.index('-i') + 1] if '-i' in command else command[-1]
            if Path(command[0]).name == tool and os.path.samefile(input_file, track):
                raise subprocess.TimeoutExpired(command, options['timeout'])
            return run(command, **options)

        with monkeypatch.context() as patch:
            patch.setattr(subprocess, 'run', probe_timeout)
            client.post('/setup/local-music', data=data)
            wait_for_scan(app)
        assert published_source(media_id) == (*source[:-1], 0)
        assert not music.catalog['tracks'][media_id]['available']
        assert client.get(media_url).status_code == 404
        assert {row['file'] for row in music.snapshot['files'].values()} == {'track.wav', 'another.wav'}

        client.post('/setup/local-music', data=data)
        wait_for_scan(app)
        assert published_source(media_id) == source
        assert client.get(media_url).content == track.read_bytes()

        # A later, verified audio replacement must still receive a different
        # source identity; retaining a timed-out source cannot hide a replacement.
        with wave.open(str(track), 'wb') as audio:
            audio.setparams((1, 2, 8000, 8000, 'NONE', ''))
            audio.writeframes(b'\x00\x40' * 8000)
        client.post('/setup/local-music', data=data)
        wait_for_scan(app)
        assert media_id not in music.snapshot['files']
        assert published_source(media_id)[-1] == 0
        assert client.get(media_url).status_code == 404


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires FFmpeg audio tools')
def test_folder_monitor_recovers_a_revision_change_during_audio_hashing(store, tmp_path, monkeypatch):
    folder = tmp_path / 'music'
    folder.mkdir()
    path = folder / 'Gary Moore - The Prophet.wav'
    with wave.open(str(path), 'wb') as audio:
        audio.setparams((1, 2, 8000, 8000, 'NONE', 'not compressed'))
        audio.writeframes(b'\x00\x40\x00\xc0' * 4000)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'The Prophet', 'length': 1000,
        'artist-credit': [{'name': 'Gary Moore'}],
    })
    acoustic_matches(store, monkeypatch, {path.read_bytes(): RECORDING})
    store.tracks.upsert_track('hashretry01', 'The Prophet', 'Gary Moore', duration_s=1,
                              available=True, library=True)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(folder)}).status_code == 200
        wait_for_identification(app)
        music = app.state.local_music
        store.tracks.associate_local_metadata(music.now())
        published = music.snapshot
        media_id, = published['files']
        identification = published['files'][media_id]['identification']
        assert identification['verified']
        association = published['files'][media_id]['source_association']
        assert association['confirmed'] and association['video_id'] == 'hashretry01'
        source = tuple(store.conn.execute('SELECT id,recording_id FROM track_sources WHERE local_id=?',
                                         (media_id,)).fetchone())
        store.settings.set_setting(acoustid.KEY, None)
        added = folder / 'A new.wav'
        shutil.copyfile(path, added)
        info = path.stat()
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
        run, interrupted, hashed = subprocess.run, [], []

        def finish_hash_then_change_revision(command, *args, **kwargs):
            result = run(command, *args, **kwargs)
            if '-hash' in command:
                hashed.append(os.fstat(kwargs['pass_fds'][0]).st_ino)
                if hashed[-1] == info.st_ino and not interrupted:
                    current = path.stat()
                    os.utime(path, ns=(current.st_atime_ns, current.st_mtime_ns + 1_000_000))
                    interrupted.append(True)
            return result

        monkeypatch.setattr(subprocess, 'run', finish_hash_then_change_revision)
        # Use the ordinary automatic poll, with the real decoder and the real
        # post-decode revision check that raised in the installed incident.
        music.check_folders()
        wait_for_scan(app)
        assert interrupted and music.last_failure == 'scan'
        assert music.snapshot['files'] == published['files']
        assert music.snapshot['folders'][str(folder)].get('available', True)
        checkpoint = json.loads(store.settings.get_setting(local_music.SCAN_CHECKPOINT))
        assert [row['file'] for row in checkpoint['files']] == [added.name]

        # The next scheduled poll retries without a manual Rescan or restart.
        music.check_folders()
        wait_for_scan(app)
        assert music.last_failure is None
        assert len(music.snapshot['files']) == 2
        recovered = music.snapshot['files'][media_id]
        assert recovered['identification'] == identification
        assert recovered['revision'] == local_music.file_revision(path.stat())
        assert recovered['source_association'] == {**association, 'revision': recovered['revision']}
        assert recovered['audio_digest'] == published['files'][media_id]['audio_digest']
        assert tuple(store.conn.execute('SELECT id,recording_id FROM track_sources WHERE local_id=?',
                                       (media_id,)).fetchone()) == source
        assert client.get(f'/local-audio/{media_id}').content == path.read_bytes()
        assert not store.settings.get_setting(local_music.SCAN_CHECKPOINT)
        assert hashed.count(added.stat().st_ino) == 1  # Completed work resumed from its checkpoint.


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires FFmpeg audio tools')
def test_rescan_preserves_identity_across_move_and_tag_rewrite(store, tmp_path, monkeypatch):
    def write_audio(path, samples):
        with wave.open(str(path), 'wb') as audio:
            audio.setparams((1, 2, 8000, 8000, 'NONE', 'not compressed'))
            audio.writeframes(samples * 4000)

    music = tmp_path / 'music'
    music.mkdir()
    original = music / 'a.wav'
    write_audio(original, b'\x00\x40\x00\xc0')
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Recording', 'length': 1000, 'artist-credit': [{'name': 'Artist'}],
    })
    acoustic_matches(store, monkeypatch, {original.read_bytes(): RECORDING})
    app = create_app(store, dict, background_work=False)
    local = app.state.local_music
    with TestClient(app, base_url='http://localhost') as client:
        def scan():
            assert client.post('/setup/local-music', data={'folder': str(music)}).status_code == 200
            wait_for_scan(app)

        scan()
        wait_for_identification(app)
        media_id, = local.snapshot['files']
        assert local.snapshot['files'][media_id]['audio_digest']
        match = local.snapshot['files'][media_id]['identification']
        metadata = {'title': 'My title', 'artist': 'Artist', 'album': 'Local album'}
        assert client.post('/songs/metadata', json={'song': {'local_id': media_id}, **metadata}).status_code == 200
        store.settings.set_setting(acoustid.KEY, None)

        moved = original.rename(music / 'b.wav')
        shutil.copyfile(moved, original)
        scan()
        assert local.snapshot['files'][media_id]['file'] == 'b.wav'
        copy_id, = set(local.snapshot['files']) - {media_id}
        assert local.catalog['tracks'][copy_id]['recordingReference'] == RECORDING
        assert len(local.catalog['entries']) == 1

        rewritten = tmp_path / 'retagged.wav'
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-i', str(moved), '-c:a', 'copy',
                        '-metadata', 'title=Retagged', str(rewritten)], check=True, capture_output=True, timeout=10)
        rewritten.replace(moved)
        scan()
        renamed = local.snapshot['files'][media_id]
        assert renamed['title'] == 'Retagged'
        assert renamed['original_tags']['container']['title'] == 'Retagged'
        assert renamed['identification'] == match
        assert {field: local.metadata(media_id)[field] for field in metadata} == metadata
        assert set(local.catalog['tracks']) == {media_id, copy_id}
        assert len(local.catalog['entries']) == 1

        parked = moved.rename(tmp_path / 'parked.wav')
        scan()
        assert media_id not in local.snapshot['files']
        assert list(local.catalog['tracks']) == [copy_id]
        assert local.catalog['tracks'][copy_id]['recordingReference'] == RECORDING
        parked.rename(moved)
        scan()
        assert set(local.catalog['tracks']) == {media_id, copy_id}
        assert local.snapshot['files'][media_id]['identification'] == match
        assert {field: local.metadata(media_id)[field] for field in metadata} == metadata

        previous_stat = moved.stat()
        write_audio(moved, b'\x00\x60\x00\xa0')
        os.utime(moved, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns))
        scan()
        assert media_id not in local.snapshot['files']
        assert copy_id in local.snapshot['files']
        assert local.catalog['tracks'][copy_id]['recordingReference'] == RECORDING
        replacement, = set(local.catalog['tracks']) - {copy_id}
        assert local.catalog['tracks'][replacement]['recordingReference'] != RECORDING
        assert client.get(f'/local-audio/{media_id}').status_code == 404


def test_identification_cannot_attach_a_recording_to_a_replaced_file(store, tmp_path, monkeypatch):
    audio = tmp_path / 'track.mp3'
    audio.write_bytes(b'original')
    monkeypatch.setattr(local_audio_files, 'read_audio_tags', lambda *_: {'duration': 180, 'recording_tag': None})

    def recording(reference, **_):
        audio.write_bytes(b'different audio while the verification is running')
        return {'id': reference, 'length': 180000, 'title': 'Track', 'artist-credit': [{'name': 'Artist'}]}

    monkeypatch.setattr(musicbrainz, 'recording_details', recording)
    acoustic_matches(store, monkeypatch, {b'original': RECORDING})
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/setup/local-music', data={'folder': str(tmp_path)}).status_code == 200
        wait_for_identification(app)
        media_id, = app.state.local_music.snapshot['files']
        row = app.state.local_music.catalog['tracks'][media_id]
        assert not row['available'] and row['identification'] is None
        assert client.get(f'/local-audio/{media_id}').status_code == 404


def test_anonymous_media_end_is_available_to_queue_without_creating_history(store):
    app = create_app(store, dict, background_work=False)
    video = 'LK1yhCZmbB8'
    with TestClient(app, base_url='http://localhost') as client:
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
            def launch():
                command = client.post('/play', json={'url': f'https://music.youtube.com/watch?v={video}', 'mixed': True})
                assert command.json()['ok']
                identity = command.json()['playback_id']
                frame = extension.receive_json()
                assert frame['type'] == 'navigate' and frame['playbackId'] == identity
                return identity

            def end(identity):
                extension.send_json({'type': 'pevent', 'kind': 'mixed-ended', 'videoId': video, 'playbackId': identity})

            def observe(identity, position):
                extension.send_json({
                    'type': 'now-heartbeat', 'videoId': video, 'title': 'Example', 'playbackId': identity,
                    'videoVerified': True, 'outputReady': True, 'position': position,
                })
                def observed():
                    snapshot = client.get('/bridge/status').json()
                    if (snapshot.get('now_playing') or {}).get('position') == position:
                        return snapshot
                wait_until(observed)
                return observed()

            first, current = launch(), launch()
            assert first != current
            end(first)
            assert observe(current, 1.3)['last_end'] is None
            extension.send_json({'type': 'now-heartbeat', 'videoId': video, 'title': 'Example',
                                 'videoVerified': True, 'outputReady': True, 'position': 1.4})
            wait_until(lambda: (client.get('/bridge/status').json().get('now_playing') or {}).get('position') == 1.4)
            extension.send_json({'type': 'pevent', 'kind': 'ended', 'videoId': video, 'outputEnded': True})
            wait_until(lambda: client.get('/bridge/status').json().get('uncertain_end'))
            uncertain = client.get('/bridge/status').json()
            assert uncertain['last_end'] is None
            assert uncertain['uncertain_end']['playback_id'] == current
            end(current)
            end(first)
            snapshot = observe(current, 4.2)
            assert snapshot['last_end'] == {'video_id': video,
                                            'sequence': uncertain['uncertain_end']['sequence'] + 1,
                                            'playback_id': current}
            assert snapshot['now_playing']['playback_id'] == current
            assert snapshot['now_playing']['output_ready']
            assert not store.accounts.get_accounts()
        assert client.get('/bridge/status').json()['last_end'] is None
