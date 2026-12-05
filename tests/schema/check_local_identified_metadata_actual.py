"""Complete existing untagged identifications using real MusicBrainz responses."""
from contextlib import closing
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.library import local_music
from yt_playlist.providers import musicbrainz
from yt_playlist.core.local_source_policy import source_available, verified_identification


ARTIFACTS = Path('/tmp/tuneconsole-1873-real-metadata/test-0001')


def test_prepare_provider_requests():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        snapshot = store.tracks.load_local_music(time.time())
        references = sorted({match['recording_id'] for row in snapshot['files'].values()
                             if not row.get('tagged') and (match := verified_identification(row))})
        assert references
        report_file('recording-requests.json').write_text(json.dumps(references, indent=2) + '\n')


def test_acquire_provider_responses():
    assert managed_database() is None, 'Provider acquisition runs outside the offline library container'
    requests = ARTIFACTS / 'recording-requests.json'
    if not requests.exists():
        pytest.skip('Prepare the actual-library recording references first')
    observations = ARTIFACTS / 'identified-recording-responses.json'
    responses = json.loads(observations.read_text())['recordings'] if observations.exists() else {}
    for reference in json.loads(requests.read_text()):
        if reference in responses:
            continue
        responses[reference] = musicbrainz.recording_details(reference)
        observations.write_text(json.dumps({
            'captured_at': time.time(), 'source': 'MusicBrainz recording_details IAO',
            'recordings': responses,
        }, indent=2) + '\n')


def test_complete_real_identified_local_metadata(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private actual-library snapshot with its read-only music mount')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        music = local_music.LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
        monkeypatch.setattr(music, '_schedule_retry', lambda: None)
        monkeypatch.setattr(music, '_identify_audio', lambda *_args: pytest.fail('Identity already established'))
        monkeypatch.setattr(music, 'youtube', lambda: pytest.fail('No YouTube audio acquisition'))
        acquired = json.loads(report_file('identified-recording-responses.json').read_text())['recordings']
        all_identified = {identity: row for identity, row in music.snapshot['files'].items()
                          if not row.get('tagged') and verified_identification(row)
                          and source_available(row, music.snapshot['folders'][row['root']])}
        identified = {identity: row for identity, row in all_identified.items()
                      if row['identification']['recording_id'] in acquired}
        assert identified, 'Acquire real MusicBrainz responses before the offline replay'
        unresolved = {identity: row for identity, row in music.snapshot['files'].items()
                      if not row.get('tagged') and not verified_identification(row)}
        sources_before = [tuple(row) for row in store.conn.execute('SELECT id,recording_id FROM track_sources ORDER BY id')]
        monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_options: acquired[reference])
        music._identify(list(identified.items()), music._identity_epoch)
        completed = {identity: music.snapshot['files'][identity]['identification'] for identity in identified}
        assert all('release_details' in match for match in completed.values()), music.snapshot.get('identity_retry')
        assert all(match['musicbrainz']['id'] == match['recording_id'] for match in completed.values())
        outcomes = []
        for identity, old in identified.items():
            match = completed[identity]
            document = acquired[match['recording_id']]
            _, year = musicbrainz.project([document], document)
            titles = {release['title'] for release in match['release_details'] if release['title']}
            expected_album = next(iter(titles)) if len(titles) == 1 and all(
                release['title'] for release in match['release_details']) else None
            source = store.conn.execute('SELECT id,album,mb_year,available FROM track_sources WHERE local_id=?',
                                        (identity,)).fetchone()
            assert match['recording_id'] == old['identification']['recording_id']
            assert (source['album'], source['mb_year']) == (expected_album, year)
            assert source['available']
            assert music.catalog['tracks'][identity]['available']
            if year:
                assert store.conn.execute("SELECT 1 FROM recording_metadata_history WHERE entry_id=? "
                                          "AND source='musicbrainz' AND field='mb_year' AND value=?",
                                          (source['id'], year)).fetchone()
            outcomes.append({'file': old['file'], 'reference': match['recording_id'],
                             'year': year, 'album': expected_album, 'releases': match['release_details']})
        assert all(music.snapshot['files'][identity] == row for identity, row in unresolved.items())
        assert all(music.snapshot['files'][identity] == row for identity, row in all_identified.items()
                   if identity not in identified)
        assert [tuple(row) for row in store.conn.execute('SELECT id,recording_id FROM track_sources ORDER BY id')] == sources_before
        # The separately requested catalog discovery still runs after metadata
        # completion and cannot mutate source associations.
        pending = [(identity, row) for identity, row, _ in music._pending_identification() if identity in identified]
        before_catalog = store.conn.total_changes
        music._identify(pending, music._identity_epoch)
        assert store.conn.total_changes == before_catalog
        assert all(music.identity_review(identity)['match'] for identity in identified)
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
        report_file('identified-metadata-coverage.json').write_text(json.dumps({
            'identified_files': len(identified), 'provider_responses': len(acquired),
            'total_identified_untagged_files': len(all_identified),
            'awaiting_provider_acquisition': len(all_identified) - len(identified),
            'with_year': sum(bool(item['year']) for item in outcomes),
            'with_unambiguous_album': sum(bool(item['album']) for item in outcomes),
            'unidentified_files_unchanged': len(unresolved), 'source_associations_unchanged': True,
            'files': outcomes,
        }, indent=2) + '\n')
