"""Preserve installed local sources, then scan and resolve audio in a private library."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import wave

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, local_source_files
from yt_playlist.library import local_scan, local_audio_files, playback_sources
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.repos import local_document_state


def test_installed_local_files_upgrade_scan_and_playback(tmp_path, monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    boundary = next(i for i, change in enumerate(regular.CHANGES) if change.name == local_source_files.NAME)
    store = Store(path)
    try:
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(store.conn, prepare_change=lambda name, now:
                store._application.prepare_migration(store, name, now))
        before = [dict(row) for row in store.conn.execute(
            "SELECT * FROM track_sources WHERE source_type='local' ORDER BY id")]
        expected = {row['local_id']: {'revision': json.loads(row['local_revision']),
                                      'details': json.loads(row['local_details'])} for row in before}
        history = list(map(tuple, store.conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        triggers = store.conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        with monkeypatch.context() as target:
            target.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
            store.init_schema()
        assert list(map(tuple, store.conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:len(history)] == history
        for row in store.conn.execute("SELECT * FROM track_sources WHERE source_type='local' ORDER BY id"):
            document = local_document_state.file_facts(store.conn, row)['local_file']
            assert document == expected[row['local_id']]
            original = next(saved for saved in before if saved['id'] == row['id'])
            assert dict(row) == {key: value for key, value in original.items()
                                 if key not in ('local_revision', 'local_details')}
        assert store.conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == triggers - 2
        report.update(preserved_sources=len(before), preserved_documents=len(expected), triggers_removed=2)
    finally:
        store.conn.close()
    for restart in range(2):
        store = Store(path)
        try:
            with monkeypatch.context() as target:
                target.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
                store.init_schema()
            for row in store.conn.execute("SELECT * FROM track_sources WHERE source_type='local'"):
                assert local_document_state.file_facts(store.conn, row)['local_file'] == expected[row['local_id']]
            assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
        finally:
            store.conn.close()
    store = Store(path)
    try:
        store.init_schema()
        folder = tmp_path / 'controlled-audio'
        folder.mkdir()
        audio = folder / 'Storage check.wav'
        with wave.open(str(audio), 'wb') as stream:
            stream.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            stream.writeframes(b'\x00\x40\x00\xc0' * 4000)
        prior = store.tracks.load_local_music(10)
        root_identity = local_audio_files.file_revision(folder.stat())[:2]
        def scan(snapshot):
            return local_scan.scan_folder(folder, root_identity, snapshot, {},
                cancelled=lambda: False, report=lambda _: None, checked=lambda _: None, now=lambda: 20.)
        scanned = scan(prior)
        identity, = set(scanned['files']) - set(prior['files'])
        assert scanned['files'][identity]['audio_digest'], 'This scan check requires FFmpeg in the test image'
        store.tracks.publish_local_sources(scanned, 20, previous=prior)
        row = store.conn.execute('SELECT * FROM track_sources WHERE local_id=?', (identity,)).fetchone()
        source_id, recording_id = row['id'], row['recording_id']
        edited = deepcopy(scanned)
        edited['files'][identity]['metadata'] = {'title': 'Listener title'}
        store.tracks.publish_local_sources(edited, 21, previous=scanned)
        moved = audio.rename(folder / 'Moved.wav')
        rescanned = scan(edited)
        assert rescanned['files'][identity]['file'] == moved.name
        store.tracks.publish_local_sources(rescanned, 22, previous=edited)
        current = store.conn.execute('SELECT * FROM catalog_tracks WHERE id=?', (source_id,)).fetchone()
        assert current['recording_id'] == recording_id and current['title'] == 'Listener title'
        music = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False, now=lambda: 23.)
        resolved = playback_sources.entry(music, {'local_id': identity, 'recording_id': recording_id})
        assert resolved and resolved['recordingId'] == recording_id
        assert resolved['mediaUrl'] == '/local-audio/' + identity
        facts = store.tracks.local_media_source(identity, 23)
        with local_audio_files.open_registered_audio(Path(facts['root']), facts) as opened:
            assert opened.read() == moved.read_bytes()
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
        report.update(restarts=2, scan='passed', metadata_edit='passed', moved_file_identity='preserved',
                      playback_resolution='passed', schema=boundary + 1)
    finally:
        store.conn.close()
    report_file('local-source-files.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
