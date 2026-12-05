"""Independent acceptance through LocalMusic's ordinary scheduled retry."""
from threading import Event, get_ident

import pytest

from yt_playlist.core.activity import Activity
from yt_playlist.integrations.acoustid import FingerprintMatch
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library import local_identification, local_music
from yt_playlist.providers import acoustid, musicbrainz


def test_scheduled_identification_progresses_past_unavailable_file_and_resumes_after_restart(
        file_backed_store, tmp_path, monkeypatch, caplog, record_property):
    store = file_backed_store
    early_reference = '11111111-1111-4111-8111-111111111111'
    later_reference = '22222222-2222-4222-8222-222222222222'
    files = {}
    for identity, name in [('early', 'Unlabelled'), ('later', 'Known Song')]:
        path = tmp_path / (identity + '.mp3')
        path.write_bytes(identity.encode())
        files[identity] = {'root': str(tmp_path), 'file': path.name,
            'revision': local_music.file_revision(path.stat()), 'title': name,
            'artist': '', 'duration': 180, 'tagged': False}
    files['later']['identification'] = {'verified': True, 'recording_id': later_reference,
        'title': 'Known Song', 'artist': 'Artist', 'duration': 180,
        'matcher': local_identification.MATCHER_VERSION}
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
                                     'files': files}, 100)
    source_ids = dict(store.conn.execute('SELECT local_id,id FROM track_sources'))
    now, connected = [100.], [False]
    acquired, published = [], []
    later_finished, early_finished = Event(), Event()
    current_work = [None]
    original_publish = store.tracks.repository.publish_local_music

    def phase(kind):
        acquired.append((kind, store.conn.execute('PRAGMA query_only').fetchone()[0],
                         current_work[0].coordinator.current, get_ident()))

    def fingerprint(audio, _demuxer):
        phase('fingerprint')
        assert audio.read() == b'early'
        return 'controlled-fingerprint'

    def lookup(_encoded, duration, **_kwargs):
        phase('acoustid')
        if not connected[0]:
            raise IntegrationUnavailable('acoustid', 'Controlled unavailable provider', 1000)
        return [FingerprintMatch(early_reference, 'fingerprint-result', .99, duration=duration)]

    def details(reference, **_kwargs):
        phase('musicbrainz:' + reference)
        return {'id': reference, 'title': 'Known Song' if reference == later_reference else 'Identified Song',
                'artist-credit': [{'name': 'Artist'}], 'length': 180000,
                'releases': [{'id': 'controlled-release', 'title': 'Original Album', 'date': '1997'}]}

    def publish(*args, **kwargs):
        published.append((store.conn.execute('PRAGMA query_only').fetchone()[0],
                          current_work[0].coordinator.current, get_ident()))
        return original_publish(*args, **kwargs)

    def start():
        work = Activity()
        work.coordinator.writer = store
        current_work[0] = work
        music = local_music.LocalMusic(store, work, lambda: False, now=lambda: now[0])
        original_results = music._publish_identification

        def results(values, epoch):
            original_results(values, epoch)
            for identity, (_, result) in values.items():
                if result.get('identification', {}).get('release_details'):
                    (early_finished if identity == 'early' else later_finished).set()

        monkeypatch.setattr(music, '_publish_identification', results)
        music.schedule_identification()
        return work, music

    def stop(work, music):
        work.close_admission()
        music.stop_identification_retry()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)

    monkeypatch.setattr(acoustid, 'configured', lambda _settings: True)
    monkeypatch.setattr(local_identification, 'fingerprint', fingerprint)
    monkeypatch.setattr(acoustid, 'lookup', lookup)
    monkeypatch.setattr(musicbrainz, 'recording_details', details)
    monkeypatch.setattr(store.tracks.repository, 'publish_local_music', publish)
    work, music = start()
    try:
        assert later_finished.wait(10), 'Later independent metadata did not progress past the unavailable first file'
        assert work.wait(5)
        first = store.tracks.load_local_music(now[0])
        assert 'identification' not in first['files']['early']
        completed_later = first['files']['later']['identification']
        assert completed_later['release_details'][0]['title'] == 'Original Album'
        retry_at = first['identity_retry']['acoustid']['at']
        assert retry_at > now[0]
        assert [row[0] for row in acquired].count('acoustid') == 1
    finally:
        stop(work, music)

    work, music = start()
    try:
        assert work.wait(5)
        assert [row[0] for row in acquired].count('acoustid') == 1
        assert music.snapshot['identity_retry']['acoustid']['at'] == retry_at
        connected[0], now[0] = True, retry_at
        music.schedule_identification()
        assert early_finished.wait(10), 'Reconnected provider did not finish the retained first file'
        assert work.wait(5)
        saved = store.tracks.load_local_music(now[0])
        assert saved['files']['early']['identification']['recording_id'] == early_reference
        assert saved['files']['later']['identification'] == completed_later
        assert 'acoustid' not in saved.get('identity_retry', {})
        assert dict(store.conn.execute('SELECT local_id,id FROM track_sources')) == source_ids
        assert [row[0] for row in acquired].count('acoustid') == 2
        assert [row[0] for row in acquired].count('musicbrainz:' + later_reference) == 1
        assert all(row[1:3] == (1, True) for row in acquired)
        assert published and all(row[:2] == (0, True) for row in published)
        assert not [record.getMessage() for record in caplog.records if record.exc_info]
        record_property('entry_point', 'schedule_identification -> named retry -> actual fingerprint/evidence pipeline; restart and reconnect')
        record_property('acquisition_phases', acquired)
        record_property('publication_phases', published)
        record_property('preserved_retry_at', retry_at)
        record_property('retained_source_ids', source_ids)
        record_property('completed_recordings', [saved['files'][key]['identification']['recording_id']
                                                 for key in ('early', 'later')])
    finally:
        stop(work, music)


@pytest.mark.parametrize('wrong_credit', [False, True], ids=['matching-credit', 'conflicting-credit'])
def test_startup_association_compares_on_reader_before_publishing_a_supported_copy(
        file_backed_store, tmp_path, monkeypatch, record_property, wrong_credit):
    store = file_backed_store
    path = tmp_path / 'controlled local.mp3'
    path.write_bytes(b'Controlled registered file; no fingerprint lookup')
    row = {'root': str(tmp_path), 'file': path.name, 'revision': local_music.file_revision(path.stat()),
           'title': 'Mirrors - Mixed', 'artist': 'PRAANA & Dezza & LEVV',
           'duration': 312, 'tagged': True}
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
                                     'files': {'association-file': row}}, 100)
    initial = store.tracks.recording_for_source('association-file')
    # Reproduce startup with existing, not-yet-reconciled sources. Only setup
    # suppresses association; the scheduled operation below uses the real owner.
    with monkeypatch.context() as setup:
        setup.setattr(store.tracks, 'associate_local_metadata', lambda *_args, **_kwargs: None)
        store.tracks.upsert_track('shared-copy', 'Mirrors (Mix Cut)', 'PRAANA', duration_s=312,
            credits=[{'name': name} for name in
                     ('PRAANA', 'Dezza', 'Another performer' if wrong_credit else 'LEVV')])
    assert store.tracks.recording_for_source('shared-copy') != initial
    work = Activity()
    work.coordinator.writer = store
    music = local_music.LocalMusic(store, work, lambda: False, now=lambda: 100)
    reads, publications = [], []
    original_rows = store.tracks.repository.local_youtube_metadata_sources
    original_publish = store.tracks.repository.publish_local_music

    def rows(*args, **kwargs):
        reads.append((store.conn.execute('PRAGMA query_only').fetchone()[0],
                      work.coordinator.current, get_ident()))
        return original_rows(*args, **kwargs)

    def publish(*args, **kwargs):
        publications.append((store.conn.execute('PRAGMA query_only').fetchone()[0],
                             work.coordinator.current, get_ident()))
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(store.tracks.repository, 'local_youtube_metadata_sources', rows)
    monkeypatch.setattr(store.tracks.repository, 'publish_local_music', publish)
    try:
        music.schedule_identification()
        assert work.wait(10), 'Startup association did not finish'
        assert music._metadata_associations_started
        same = (store.tracks.recording_for_source('association-file') ==
                store.tracks.recording_for_source('shared-copy'))
        assert same is not wrong_credit
        saved = music.snapshot['files']['association-file']
        assert bool(saved.get('source_association')) is not wrong_credit
        assert 'identification' not in saved
        assert reads and all(item[:2] == (1, True) for item in reads)
        if wrong_credit:
            assert not publications
            assert store.tracks.recording_for_source('association-file') == initial
        else:
            assert saved['source_association']['basis'] == 'recording_metadata'
            assert saved['source_association']['video_id'] == 'shared-copy'
            assert publications and all(item[:2] == (0, True) for item in publications)
        assert len({item[-1] for item in reads}) == 1
        if publications:
            assert len({item[-1] for item in publications}) == 1
            assert {item[-1] for item in reads}.isdisjoint(item[-1] for item in publications)
        record_property('entry_point', 'LocalMusic.schedule_identification -> Activity.start_worker -> _associate_metadata')
        record_property('comparison_query_only', reads)
        record_property('local_publications', publications)
        record_property('wrong_credit', wrong_credit)
        record_property('same_recording', same)
    finally:
        work.close_admission()
        music.stop_identification_retry()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


@pytest.mark.parametrize('replace_file', [False, True], ids=['same-file', 'replaced-file'])
def test_scheduled_metadata_retry_has_readonly_acquisition_and_checked_publication(
        file_backed_store, tmp_path, monkeypatch, record_property, replace_file):
    store = file_backed_store
    path = tmp_path / 'identified.mp3'
    path.write_bytes(b'private controlled audio source')
    reference = '11111111-1111-4111-8111-111111111111'
    identification = {'verified': True, 'recording_id': reference, 'title': 'Identified Song',
                      'artist': 'Artist', 'duration': 180, 'matcher': 'acoustid-musicbrainz-v1'}
    row = {'root': str(tmp_path), 'file': path.name, 'revision': local_music.file_revision(path.stat()),
           'title': path.stem, 'artist': '', 'duration': 180, 'tagged': False,
           'identification': identification}
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
                                     'files': {'review-local-file': row}}, 100)
    source_before = tuple(store.conn.execute(
        "SELECT id,recording_id FROM track_sources WHERE local_id='review-local-file'").fetchone())
    work = Activity()
    work.coordinator.writer = store
    music = local_music.LocalMusic(store, work, lambda: False, now=lambda: 100)
    completed = Event()
    acquisitions, publications = [], []
    original_publish = store.tracks.repository.publish_local_music
    original_results = music._publish_identification

    def acquire(recording_id, **_kwargs):
        acquisitions.append((recording_id, store.conn.execute('PRAGMA query_only').fetchone()[0],
                             work.coordinator.current, get_ident()))
        if replace_file:
            path.write_bytes(b'a different audio file replacing the original revision')
        return {'id': reference, 'title': 'Identified Song', 'artist-credit': [{'name': 'Artist'}],
                'length': 180000, 'releases': [
                    {'id': 'review-release', 'title': 'Original Album', 'date': '1997-04-01'}]}

    def publish(*args, **kwargs):
        publications.append((store.conn.execute('PRAGMA query_only').fetchone()[0],
                             work.coordinator.current, get_ident()))
        return original_publish(*args, **kwargs)

    def observe_results(results, epoch):
        original_results(results, epoch)
        if results:
            completed.set()

    monkeypatch.setattr(musicbrainz, 'recording_details', acquire)
    monkeypatch.setattr(store.tracks.repository, 'publish_local_music', publish)
    monkeypatch.setattr(music, '_publish_identification', observe_results)
    monkeypatch.setattr(music, '_identify_audio', lambda *_args: pytest.fail('Already identified file'))
    try:
        music.schedule_identification()
        assert completed.wait(10), 'The scheduled metadata turn did not publish a result'
        work.command(music.stop_identification_retry)
        assert work.wait(5)
        saved = music.snapshot['files']['review-local-file']
        source = store.conn.execute(
            "SELECT id,recording_id,title,artist,album,mb_year FROM track_sources "
            "WHERE local_id='review-local-file'").fetchone()
        assert tuple(source)[:2] == source_before
        assert acquisitions and len(acquisitions) == 1
        assert acquisitions[0][:3] == (reference, 1, True)
        assert publications and all(item[:2] == (0, True) for item in publications)
        assert len({item[-1] for item in publications}) == 1
        assert {item[-1] for item in acquisitions}.isdisjoint(item[-1] for item in publications)
        if replace_file:
            assert saved['identification'] == identification
            assert saved['identity_evidence']['reason'] == 'file_changed'
            assert (source['album'], source['mb_year']) == (None, None)
        else:
            assert saved['identification']['release_details'][0]['title'] == 'Original Album'
            assert tuple(source)[2:] == ('Identified Song', 'Artist', 'Original Album', '1997')
        record_property('entry_point', 'LocalMusic.schedule_identification -> named retry -> start_worker')
        record_property('provider_query_only', acquisitions[0][1])
        record_property('publication_query_only', [item[0] for item in publications])
        record_property('observed_source', tuple(source))
        record_property('replaced_file', replace_file)
    finally:
        work.close_admission()
        music.stop_identification_retry()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)
