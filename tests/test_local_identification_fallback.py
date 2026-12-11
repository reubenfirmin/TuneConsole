"""Verify local identity using fingerprints and attributable metadata, never remote audio."""
from types import SimpleNamespace

import pytest

from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library import local_identification_fallback as fallback, local_music
from yt_playlist.providers import musicbrainz
from yt_playlist.core.local_source_policy import verified_identification
from yt_playlist.core.activity import Activity


REFERENCE = '11111111-1111-4111-8111-111111111111'
OTHER = '22222222-2222-4222-8222-222222222222'


@pytest.fixture
def recording():
    return {'id': REFERENCE, 'title': 'Song (Original Mix)', 'artist-credit': [{'name': 'Artist'}],
            'length': 180000, 'releases': [{'id': OTHER, 'title': 'Album'}]}


@pytest.fixture
def row(tmp_path):
    path = tmp_path / 'Song (Original Mix).mp3'
    path.write_bytes(b'local recording')
    return {'title': 'Song (Original Mix)', 'artist': 'Artist', 'album': 'Album', 'duration': 180,
            'tagged': True, 'root': str(tmp_path), 'file': path.name,
            'revision': local_music.file_revision(path.stat())}


@pytest.mark.parametrize('tag', [False, True])
def test_exact_file_metadata_identifies_without_claiming_acoustid(monkeypatch, row, recording, tag):
    if tag:
        row['recording_tag'] = REFERENCE
    searches = []
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *a, **k: searches.append(a) or [recording])
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *a, **k: recording)
    match = fallback.metadata_match(row, store=object())
    assert verified_identification({'identification': match}) == match
    assert match['recording_id'] == REFERENCE
    assert match['matcher'] == fallback.MATCHER_VERSION
    assert 'acoustid' not in match
    assert len(searches) == (0 if tag else 1)


@pytest.mark.parametrize('change', ['duration', 'title', 'artist', 'rejected', 'ambiguous', 'untagged'])
def test_uncertain_file_tags_do_not_identify(monkeypatch, row, recording, change):
    candidate = dict(recording)
    if change == 'duration':
        candidate['length'] = 150000
    elif change == 'title':
        candidate['title'] = 'Song (Live)'
    elif change == 'artist':
        candidate['artist-credit'] = [{'name': 'Another Artist'}]
    elif change == 'rejected':
        row['rejected_recordings'] = [REFERENCE]
    elif change == 'untagged':
        row['tagged'] = False
    candidates = [candidate, {**candidate, 'id': OTHER}] if change == 'ambiguous' else [candidate]
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *a, **k: candidates)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *a, **k: candidate)
    assert fallback.metadata_match(row, store=object()) is None


def test_tags_are_checked_against_exact_recording_details(monkeypatch, row, recording):
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *a, **k: [recording])
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *a, **k: {**recording, 'title': 'Song (Live)'})
    assert fallback.metadata_match(row, store=object()) is None


def test_embedded_recording_id_cannot_override_conflicting_title_without_artist(monkeypatch, row, recording):
    row.update(recording_tag=REFERENCE, artist='')
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *a, **k: {**recording, 'title': 'Song (Live)'})
    assert fallback.metadata_match(row, store=object()) is None


@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize('matched', [False, True])
def test_fallback_uses_metadata_without_requesting_remote_audio(monkeypatch, row, recording, existing, matched):
    calls = []
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *a, **k: calls.append('search') or (
        [recording] if matched else []))
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *a, **k: recording)
    # This client permits metadata search only, with no audio acquisition API.
    youtube = SimpleNamespace(search=lambda query, filter, **options: calls.append(filter) or [])
    music = SimpleNamespace(store=object(), now=lambda: 100, youtube=lambda: youtube)
    evidence = {'reason': 'no_match', 'candidates': []}
    if existing:
        evidence['fallback'] = {'metadata_checked': False, 'complete': False, 'uploads': {
            'abcdefghijk': {'reason': 'no_recording', 'complete': False}}}
    result = fallback.resolve(music, row, evidence)
    if matched:
        assert calls == ['search']
    else:
        assert calls[0] == 'search'
        assert set(calls[1:]) == {'songs', 'videos', 'albums'}
    completed_calls = list(calls)
    assert bool(result.get('identification')) == matched
    assert result['identity_evidence']['fallback']['complete']
    assert result['identity_evidence']['reason'] == ('identified' if matched else 'no_match')
    assert fallback.resolve(music, row, result['identity_evidence']) == {
        'identity_evidence': result['identity_evidence']}
    assert calls == completed_calls


def test_metadata_fallback_retries_only_the_unfinished_lookup(monkeypatch, row, recording):
    def unavailable(*args, **kwargs):
        raise IntegrationUnavailable('musicbrainz', 'Unavailable', 1000)

    monkeypatch.setattr(musicbrainz, 'recording_candidates', unavailable)
    music = SimpleNamespace(store=object(), now=lambda: 100)
    deferred = fallback.resolve(music, row, {'reason': 'no_match'})
    assert not deferred['identity_evidence']['fallback']['complete']
    assert deferred['identity_evidence']['fallback']['retry_at'] == 1000
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *a, **k: [recording])
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *a, **k: recording)
    completed = fallback.resolve(music, row, deferred['identity_evidence'])
    assert completed['identification']['recording_id'] == REFERENCE
    assert completed['identity_evidence']['fallback']['complete']
    assert completed['identity_evidence']['fallback']['metadata_checked']


def test_fallback_runs_after_file_acoustid_miss(store, row, recording, monkeypatch):
    from yt_playlist.providers import acoustid

    monkeypatch.setattr(acoustid, 'configured', lambda settings: True)
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *a, **k: [recording])
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *a, **k: recording)
    store.tracks.publish_local_music({'folders': {row['root']: {'available': True}},
                                      'files': {'local-file': row}}, 1)
    work = Activity()
    work.close_admission()
    music = local_music.LocalMusic(store, work, lambda: False)
    monkeypatch.setattr(music, '_identify_audio', lambda *a: {'reason': 'no_match', 'candidates': []})
    monkeypatch.setattr(music, '_schedule_retry', lambda: None)
    music._identify([('local-file', row)], music._identity_epoch)
    assert music.snapshot['files']['local-file']['identification']['recording_id'] == REFERENCE
    # The newly usable recording now gets a separate metadata-only catalog pass.
    pending = [(identity, saved) for identity, saved, _ in music._pending_identification()]
    assert [identity for identity, _ in pending] == ['local-file']
    monkeypatch.setattr(music, '_identify_audio', lambda *_args: pytest.fail('Already identified'))
    music._identify(pending, music._identity_epoch)
    assert list(music._pending_identification()) == []
