"""Replay current local-file evidence with separately acquired MusicBrainz replies.

Acquire outside the offline library container, then run only the replay through
test-library with the registered music folder mounted read-only.
"""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.library import local_music
from yt_playlist.providers import acoustid, coverart, musicbrainz


ARTIFACTS = Path('/tmp/tuneconsole-1873-policy-actual/test-0001')
REFERENCES = {
    'Stranger In A Strange World': '9ee6bd38-402f-49c4-852e-f8060bea6c63',
    'Myrtle Avenue': 'e85c9dd9-facd-44bb-a9e2-e8751c471216',
    'Dazz': 'cbb58ad6-12f8-42dc-8722-dd33dbf10d5e',
}
ARTISTS = {'Stranger In A Strange World': 'Guy J', 'Myrtle Avenue': 'Floating Points', 'Dazz': 'Taucher'}


def test_acquire_musicbrainz_responses():
    assert managed_database() is None, 'Acquire provider evidence outside the offline container'
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    destination = ARTIFACTS / 'musicbrainz.json'
    observations = json.loads(destination.read_text()) if destination.exists() else {
        'captured_at': time.time(), 'provider': 'MusicBrainz recording details and search', 'recordings': {}}
    for reference in REFERENCES.values():
        if reference not in observations['recordings']:
            observations['recordings'][reference] = musicbrainz.recording_details(reference)
            destination.write_text(json.dumps(observations, indent=2) + '\n')
    if 'dazz_search' not in observations:
        observations['dazz_search'] = musicbrainz.recording_candidates('Dazz', 'Taucher')
        destination.write_text(json.dumps(observations, indent=2) + '\n')
    assert all(value['id'] == reference for reference, value in observations['recordings'].items())
    assert any(item['id'] == REFERENCES['Dazz'] for item in observations['dazz_search'])


def test_reconsider_named_files_with_real_saved_evidence(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private actual-library snapshot with its read-only music mount')
    observations = json.loads(report_file('musicbrainz.json').read_text())
    monkeypatch.setattr(musicbrainz, 'recording_details',
                        lambda reference, **_kwargs: observations['recordings'][reference])
    monkeypatch.setattr(musicbrainz, 'recording_candidates',
                        lambda title, artist, **_kwargs: observations['dazz_search']
                        if (title, artist) == ('Dazz', 'Taucher') else pytest.fail((title, artist)))
    # Artwork acquisition is independent; keep the real release IDs available
    # to that worker without contacting a CDN from the offline snapshot.
    monkeypatch.setattr(coverart, 'lookup', lambda *_args, **_kwargs:
                        SimpleNamespace(status='retry', url=None, retry_in=60))
    monkeypatch.setattr(acoustid, 'configured', lambda *_args: True)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        music = local_music.LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
        monkeypatch.setattr(music, '_schedule_retry', lambda: None)
        monkeypatch.setattr(music, '_identify_audio', lambda *_args: pytest.fail('Do not repeat fingerprinting'))
        monkeypatch.setattr(music, 'youtube', lambda: pytest.fail('These named matches need no YouTube access'))
        before = deepcopy(music.snapshot['files'])
        selected = {}
        for title in REFERENCES:
            matches = [(identity, row) for identity, row in before.items()
                       if Path(row['file']).stem == f'{ARTISTS[title]} - {title}']
            assert len(matches) == 1, (title, [row['file'] for _, row in matches])
            identity, row = matches[0]
            assert not row.get('identification'), (title, row.get('identification'))
            selected[identity] = title
        due = {identity for identity, _, deadline in music._pending_identification()
               if deadline is not None and deadline <= music.now()}
        assert set(selected) <= due
        youtube_before = [tuple(row) for row in store.conn.execute(
            "SELECT id,recording_id FROM track_sources WHERE source_type='youtube' ORDER BY id")]
        music._identify([(identity, before[identity]) for identity in selected], music._identity_epoch)
        saved = store.tracks.load_local_music(time.time())['files']
        outcomes = []
        for identity, title in selected.items():
            row, match = saved[identity], saved[identity].get('identification')
            assert match and match['recording_id'] == REFERENCES[title], row
            assert match['musicbrainz'] == observations['recordings'][REFERENCES[title]]
            assert match['release_references']
            assert match['release_details']
            assert match['year']
            source = store.conn.execute('SELECT artwork_release_ids FROM track_sources WHERE local_id=?',
                                        (identity,)).fetchone()
            assert set(json.loads(source['artwork_release_ids'])) == set(match['release_references'])
            assert music.catalog['tracks'][identity]['available']
            assert music.identity_review(identity)['match']['recording_id'] == REFERENCES[title]
            outcomes.append({'file': row['file'], 'before': before[identity]['identity_evidence']['reason'],
                             'after': row['identity_evidence']['reason'], 'identification': match})
        assert all(row == saved[identity] for identity, row in before.items() if identity not in selected)
        assert youtube_before == [tuple(row) for row in store.conn.execute(
            "SELECT id,recording_id FROM track_sources WHERE source_type='youtube' ORDER BY id")]
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
        report.update(provider_capture=observations['captured_at'], files=outcomes,
                      fingerprinting_repeated=False, youtube_sources_unchanged=True,
                      other_local_files_unchanged=True,
                      preserved_identifications=[row['file'] for row in before.values() if row.get('identification')],
                      artwork='Release IDs retained; CDN request controlled as deferred')
        report_file('matching-policy.json').write_text(json.dumps(report, indent=2) + '\n')
