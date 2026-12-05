"""Normal local folder entry after a Spotify import in a private actual catalog.

The WAV files supply controlled filename/duration evidence, not fingerprints.
Provider metadata is a retained public response; all provider writes are fakes.
"""
from contextlib import closing
import json
from pathlib import Path
import time
import wave

from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from tests.test_spotify_library_import import _zip
from yt_playlist.core.store import Store
from yt_playlist.library.spotify_library import import_spotify_library
from yt_playlist.library import local_identification
from yt_playlist.providers import acoustid, spotify
from yt_playlist.web.app import create_app


def test_normal_folder_scan_associates_the_imported_recording_and_preserves_live_version(tmp_path, monkeypatch):
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed private actual-library snapshot')
    assert local_identification.audio_tool('ffprobe'), 'Use an actual-library runtime with ffprobe'
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.1.21.dev0')
    monkeypatch.setattr(acoustid, 'configured', lambda settings: False)
    monkeypatch.setattr(spotify, 'track_metadata', lambda uri: {
        'title': 'Psychic Attack', 'artists': [{'name': 'Rod Modell'}], 'duration_s': 366.106})
    upload = {'videoId': 'nTPowpLULsw', 'title': 'ROD MODELL - Psychic Attack',
              'artists': [{'name': 'AIXELENT', 'id': 'UC-uploader'}],
              'duration_seconds': 373, 'videoType': 'MUSIC_VIDEO_TYPE_UGC'}
    searches = []

    class MetadataClient(FakeClient):
        def search(self, query, filter='songs', **options):
            searches.append((query, filter))
            self._catalog[upload['videoId']] = upload
            return [upload] if filter == 'videos' else []

    raw = _zip({'Playlist.json': {'playlists': [{'name': '1987 normal local entry', 'items': [
        {'track': {'trackName': 'Psychic Attack', 'artistName': 'Rod Modell',
                   'albumName': 'Captagon', 'trackUri': 'spotify:track:psychic'}}]}]}})
    folder = tmp_path / 'new music folder'
    folder.mkdir()
    for name in ('Rod Modell - Psychic Attack', 'Rod Modell - Psychic Attack (Live)'):
        with wave.open(str(folder / (name + '.wav')), 'wb') as audio:
            audio.setnchannels(1)
            audio.setsampwidth(1)
            audio.setframerate(8000)
            audio.writeframes(b'\x80' * (366 * 8000))
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        account = store.accounts.upsert_account('1987 controlled provider', '1987-controlled', False)
        provider = MetadataClient()
        report = import_spotify_library(store, raw, provider, account, time.time())
        assert report['tracks_imported'] == 1 and report['tracks_unmatched'] == 0
        playlist = next(row for row in store.playlists.get_playlists() if row.title == '1987 normal local entry')
        entry, = store.playlists.device_playlist(playlist.id)['entries']
        target = entry['recording_id']
        app = create_app(store, lambda: {account: provider}, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            response = client.post('/setup/local-music', headers={'HX-Request': 'true'},
                                   data={'folder': str(folder), 'library': 'true'})
            assert response.status_code == 200
            deadline = time.monotonic() + 60
            while app.state.local_music.progress is not None and time.monotonic() < deadline:
                time.sleep(.05)
            assert app.state.local_music.progress is None
            assert app.state.local_music.last_failure is None
            files = {Path(row['file']).stem: (identity, row)
                     for identity, row in app.state.local_music.snapshot['files'].items()
                     if row['root'] == str(folder)}
            assert len(files) == 2
            matched, local = files['Rod Modell - Psychic Attack']
            different, live = files['Rod Modell - Psychic Attack (Live)']
            evidence.update(import_report=report, searches=searches,
                recording=target, local_id=matched, contrasting_local_id=different,
                local=local, live=live, entry='/setup/local-music',
                comparison_rows=[row for row in store.tracks.repository.local_youtube_metadata_sources()
                                 if 'psychic attack' in row['title'].casefold()],
                saved_upload=store.tracks.track_detail(upload['videoId']))
            report_file('spotify-local-normal-entry.json').write_text(json.dumps(evidence, indent=2) + '\n')
            assert store.tracks.recording_for_source(matched) == target
            assert store.tracks.recording_for_source(different) != target
            assert not local.get('identification') and not live.get('identification')
            assert local['source_association']['confirmed']
            assert local['source_association']['basis'] == 'recording_metadata'
            assert local['source_association']['local']['basis'] == 'filename'
            page = client.get('/library/local', params={'q': 'Psychic Attack'})
            assert page.status_code == 200
            report_file('spotify-local-normal-entry.html').write_text(page.text)
            evidence.update(import_report=report, searches=searches,
                recording=target, local_id=matched, contrasting_local_id=different,
                local=local, live=live, entry='/setup/local-music',
                input='Two generated WAVs; filename and measured duration; no verified external identity')
        restarted = Store(path)
        with closing(restarted.conn):
            restarted.init_schema()
            assert restarted.tracks.recording_for_source(matched) == target
            assert restarted.tracks.recording_for_source(different) != target
            evidence['association_survives_restart'] = True
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
        report_file('spotify-local-normal-entry.json').write_text(json.dumps(evidence, indent=2) + '\n')
