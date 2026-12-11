"""Identified audio shares exact copies and offers other versions for review."""
from types import SimpleNamespace

import pytest

from yt_playlist.library import local_music
from yt_playlist.providers import acoustid, musicbrainz


REFERENCE = '11111111-1111-4111-8111-111111111111'


@pytest.fixture
def local_file(store, tmp_path, monkeypatch):
    path = tmp_path / 'unlabeled.mp3'
    path.write_bytes(b'local fixture; provider audio identification is controlled')
    row = {'root': str(tmp_path), 'file': path.name, 'revision': local_music.file_revision(path.stat()),
           'title': path.stem, 'artist': '', 'duration': 180, 'tagged': False}
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
                                      'files': {'local-file': row}}, 1)
    monkeypatch.setattr(acoustid, 'configured', lambda *_args: True)
    music = local_music.LocalMusic(store, SimpleNamespace(accepting=False), lambda: False,
                                  now=lambda: 100, youtube=lambda: pytest.fail('No YouTube acquisition'))
    monkeypatch.setattr(music, '_schedule_retry', lambda: None)
    monkeypatch.setattr(music, '_identify_audio', lambda *_args: {
        'reason': 'metadata_pending', 'candidates': [
            {'recording_id': REFERENCE, 'score': .99, 'acoustid_id': 'acoustic', 'confirmable': True}]})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: {
        'id': REFERENCE, 'title': 'Song', 'artist-credit': [{'name': 'Artist'}], 'length': 180000})
    return music, row


def identify(music, row):
    music._identify([('local-file', row)], music._identity_epoch)
    row = music.snapshot['files']['local-file']
    assert row['identification']['recording_id'] == REFERENCE
    assert music.catalog['tracks']['local-file']['available']
    return row


def run_catalog_search(music):
    pending = [(identity, row) for identity, row, at in music._pending_identification() if at <= music.now()]
    assert [identity for identity, _ in pending] == ['local-file']
    music._identify(pending, music._identity_epoch)


def test_worker_searches_identified_metadata_after_publishing_playable_audio(store, local_file, monkeypatch):
    music, row = local_file
    for video, title, artist, saved in [
        ('catalog0001', 'Song', 'Artist', True), ('catalog0002', 'Song (Live)', 'Artist', True),
        ('catalog0003', 'Song (Radio Edit)', 'Artist', True),
        ('catalog0004', 'Song', 'Other Artist', True), ('catalog0005', 'Song', 'Artist', False),
    ]:
        store.tracks.upsert_track(video, title, artist, duration_s=180, available=True, library=saved)
    searches = []
    original = store.tracks.local_catalog_review_candidates

    def search(descriptions, duration, **options):
        assert music.catalog['tracks']['local-file']['available']
        assert music.snapshot['files']['local-file']['identification']['recording_id'] == REFERENCE
        searches.append((descriptions, duration, options))
        return original(descriptions, duration, **options)

    monkeypatch.setattr(store.tracks, 'local_catalog_review_candidates', search)
    identify(music, row)
    sources = dict(store.conn.execute('SELECT id,recording_id FROM track_sources'))
    assert not searches
    monkeypatch.setattr(music, '_identify_audio', lambda *_args: pytest.fail('Already identified'))
    monkeypatch.setattr(acoustid, 'configured', lambda *_args: False)
    run_catalog_search(music)
    assert searches == [([('Song', 'Artist')], 180, {'identified': True})]
    review = music.identity_review('local-file')
    assert [candidate['video_id'] for candidate in review['catalog_candidates']] == [
        'catalog0001', 'catalog0002', 'catalog0003', 'catalog0005']
    # The formerly unsaved upload is now a source of this Library recording.
    assert store.tracks.recording_for_source('catalog0005') == store.tracks.recording_for_source('local-file')
    assert dict(store.conn.execute('SELECT id,recording_id FROM track_sources')) == sources
    assert not list(music._pending_identification())
    for candidate in review['catalog_candidates']:
        assert candidate['reviewed_reference'] is None
        assert not music.review_identity('local-file', review['token'], 'confirm_source', candidate['video_id'])


def test_open_dialog_updates_after_background_catalog_search(store, local_file, monkeypatch):
    import re
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    music, row = local_file
    store.tracks.upsert_track('catalog0001', 'Song (Live)', 'Artist', duration_s=180, available=True)
    identify(music, row)
    app = create_app(store, dict, background_work=False)
    music = app.state.local_music
    monkeypatch.setattr(music, '_schedule_retry', lambda: None)
    with TestClient(app, base_url='http://localhost') as client:
        initial = client.get('/track/local-file/recording-review')
        assert initial.status_code == 200
        poll = re.search(r'hx-get="([^"]+recording-review\?revision=[^"]+)"', initial.text)[1]
        assert client.get(poll).status_code == 204
        assert 'Song (Live)' not in initial.text
        run_catalog_search(music)
        updated = client.get(poll)
        assert updated.status_code == 200
        assert 'Song (Live)' in updated.text
        assert 'Possible catalog versions' in updated.text


def test_catalog_search_resumes_on_restart_without_reidentifying(store, local_file, monkeypatch):
    music, row = local_file
    identify(music, row)
    restarted = local_music.LocalMusic(store, SimpleNamespace(accepting=False), lambda: False, now=lambda: 100)
    monkeypatch.setattr(restarted, '_schedule_retry', lambda: None)
    monkeypatch.setattr(restarted, '_identify_audio', lambda *_args: pytest.fail('Already identified'))
    run_catalog_search(restarted)
    assert restarted.identity_review('local-file')['match']['recording_id'] == REFERENCE
    assert not list(restarted._pending_identification())


def test_catalog_references_follow_a_corrected_title_without_changing_identity(store, local_file):
    music, row = local_file
    store.tracks.upsert_track('catalog0001', 'Song', 'Artist', duration_s=180, available=True)
    store.tracks.upsert_track('catalog0002', 'Corrected Song', 'Artist', duration_s=180, available=True)
    identify(music, row)
    run_catalog_search(music)
    assert music.identity_review('local-file')['catalog_candidates'][0]['video_id'] == 'catalog0001'
    recording = store.tracks.recording_for_source('local-file')
    assert music.edit_metadata('local-file', {'title': 'Corrected Song'})
    assert not music.identity_review('local-file')['catalog_candidates']
    run_catalog_search(music)
    assert {candidate['video_id'] for candidate in music.identity_review('local-file')['catalog_candidates']} == {
        'catalog0001', 'catalog0002'}
    assert store.tracks.recording_for_source('local-file') == recording


def test_catalog_results_cannot_publish_after_identification_is_unlinked(store, local_file, monkeypatch):
    music, row = local_file
    identify(music, row)

    def search(*_args, **_kwargs):
        review = music.identity_review('local-file')
        assert music.review_identity('local-file', review['token'], 'unlink', REFERENCE)
        return [{'video_id': 'stale'}]

    monkeypatch.setattr(store.tracks, 'local_catalog_review_candidates', search)
    run_catalog_search(music)
    assert 'local-file' not in music._catalog_reviews
    assert music.snapshot['files']['local-file'].get('identification') is None


def test_catalog_failure_defers_search_and_preserves_playable_identification(store, local_file, monkeypatch):
    music, row = local_file
    identify(music, row)
    original = store.tracks.local_catalog_review_candidates

    def unavailable(*_args, **_kwargs):
        raise RuntimeError('Temporary catalog read failure')

    monkeypatch.setattr(store.tracks, 'local_catalog_review_candidates', unavailable)
    run_catalog_search(music)
    assert music.catalog['tracks']['local-file']['available']
    assert music.identity_review('local-file')['match']['recording_id'] == REFERENCE
    pending, = music._pending_identification()
    assert pending[2] > music.now()
    monkeypatch.setattr(store.tracks, 'local_catalog_review_candidates', original)
    monkeypatch.setattr(music, 'now', lambda: pending[2])
    run_catalog_search(music)
    assert not list(music._pending_identification())
