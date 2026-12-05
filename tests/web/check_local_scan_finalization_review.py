"""Independent folder admission, native audio probing and saved source publication."""
from threading import Event, get_ident
import wave

import pytest
from fastapi.testclient import TestClient

from tests.home_fixture_support import without_metadata_providers
from yt_playlist.library import local_music
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('without_metadata_providers')


def test_http_folder_scan_uses_reader_and_preserves_its_registered_source_on_rescan(
        file_backed_store, tmp_path, monkeypatch, caplog, record_property):
    store = file_backed_store
    folder = tmp_path / 'music'
    folder.mkdir()
    path = folder / 'Private song.wav'
    with wave.open(str(path), 'wb') as audio:
        audio.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\x00\x01' * 8000)
    original_bytes = path.read_bytes()
    app = create_app(store, dict, now_fn=lambda: 1000., background_work=False)
    music, work = app.state.local_music, app.state.ctx.work
    finished = Event()
    probes, publications = [], []
    original_tags = local_music.read_audio_tags
    original_publish = store.tracks.repository.publish_local_music
    original_scan = music._scan

    def tags(*args, **kwargs):
        probes.append((store.conn.execute('PRAGMA query_only').fetchone()[0],
                       work.coordinator.current, get_ident()))
        return original_tags(*args, **kwargs)

    def publish(*args, **kwargs):
        publications.append((store.conn.execute('PRAGMA query_only').fetchone()[0],
                             work.coordinator.current, get_ident()))
        return original_publish(*args, **kwargs)

    def scan(*args, **kwargs):
        try:
            return original_scan(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(local_music, 'read_audio_tags', tags)
    monkeypatch.setattr(store.tracks.repository, 'publish_local_music', publish)
    monkeypatch.setattr(music, '_scan', scan)
    with TestClient(app, base_url='http://localhost') as client:
        response = client.post('/setup/local-music', data={'folder': str(folder)},
                               headers={'HX-Request': 'true'})
        assert response.status_code == 200, response.text
        assert finished.wait(10), 'Normal folder scan did not finish'
        assert work.wait(5)
        assert music.last_failure is None
        identity, row = next(iter(music.snapshot['files'].items()))
        assert row['file'] == path.name and row['duration'] == 1 and row['audio_digest']
        source = tuple(store.conn.execute(
            'SELECT id,recording_id,local_path,available FROM track_sources WHERE local_id=?',
            (identity,)).fetchone())
        assert source[2:] == (str(path), 1)
        listing = client.get('/library/local/tracks')
        assert listing.status_code == 200 and 'Private song' in listing.text
        media = client.get(f'/local-audio/{identity}', headers={'Range': 'bytes=0-15'})
        assert media.status_code == 206 and media.content == original_bytes[:16]

        finished.clear()
        response = client.post('/setup/local-music', data={'folder': str(folder)},
                               headers={'HX-Request': 'true'})
        assert response.status_code == 200, response.text
        assert finished.wait(10), 'Normal rescan did not finish'
        assert work.wait(5)
        assert music.last_failure is None
        assert set(music.snapshot['files']) == {identity}
        assert tuple(store.conn.execute(
            'SELECT id,recording_id,local_path,available FROM track_sources WHERE local_id=?',
            (identity,)).fetchone()) == source
        assert path.read_bytes() == original_bytes
        assert probes and all(row[:2] == (1, True) for row in probes)
        assert publications and all(row[:2] == (0, True) for row in publications)
        assert len({row[-1] for row in publications}) == 1
        assert {row[-1] for row in probes}.isdisjoint(row[-1] for row in publications)
        assert not [record.getMessage() for record in caplog.records if record.exc_info]
        record_property('entry_point', 'POST /setup/local-music -> LocalMusic.start_scan -> Activity.start_worker -> native scan')
        record_property('probe_phases', probes)
        record_property('publication_phases', publications)
        record_property('registered_source_after_scan_and_rescan', source)
        record_property('served_listing_and_audio', (listing.status_code, media.status_code))
