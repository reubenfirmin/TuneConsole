"""Named local identification failures and contrasting wrong-recording evidence."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from yt_playlist.integrations.acoustid import FingerprintMatch
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library import local_filename_formats, local_identification as identify, local_music
from yt_playlist.library import local_identification_fallback as fallback
from yt_playlist.providers import acoustid, musicbrainz


GUY = '9ee6bd38-402f-49c4-852e-f8060bea6c63'
MYRTLE = 'e85c9dd9-facd-44bb-a9e2-e8751c471216'
EXCERPT = 'b853a537-e7c3-4735-9067-9e4a40a8d99b'
DAZZ = 'cbb58ad6-12f8-42dc-8722-dd33dbf10d5e'


def document(reference, title, artist, seconds, album='Album'):
    return {'id': reference, 'title': title, 'artist-credit': [{'name': name} for name in artist.split(' & ')],
            'length': round(seconds * 1000), 'releases': [{'id': GUY, 'title': album, 'date': '2025'}]}


def worker(store, tmp_path, monkeypatch, title, duration, evidence, *, youtube=None, **extra):
    path = tmp_path / (title + '.mp3')
    path.write_bytes(b'local audio fixture')
    row = {'title': title, 'artist': '', 'tagged': False, 'duration': duration, 'root': str(tmp_path),
           'file': path.name, 'revision': local_music.file_revision(path.stat()),
           'identity_evidence': evidence, **extra}
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
                                     'files': {'local-file': row}}, 1)
    music = local_music.LocalMusic(store, SimpleNamespace(accepting=False), lambda: False,
                                   now=lambda: 100, youtube=lambda: youtube)
    monkeypatch.setattr(acoustid, 'configured', lambda _settings: True)
    monkeypatch.setattr(music, '_schedule_retry', lambda: None)
    monkeypatch.setattr(music, '_identify_audio', lambda *_args: pytest.fail('Do not repeat fingerprint lookup'))
    return music, music.snapshot['files']['local-file']


@pytest.mark.parametrize('reference,title,artist,seconds,length,score,reason', [
    (GUY, 'Stranger In A Strange World', 'Guy J', 459, 458.975, .9499211, 'weak_match'),
    (MYRTLE, 'Myrtle Avenue', 'Floating Points', 603, 597, .9932423, 'metadata_duration'),
])
def test_worker_reconsiders_reported_fingerprint_failures(
        store, tmp_path, monkeypatch, reference, title, artist, seconds, length, score, reason):
    candidate = {'recording_id': reference, 'acoustid_id': GUY, 'score': score,
                 'title': title, 'artist': artist, 'duration': seconds, 'contender': True,
                 'confirmable': reason != 'metadata_duration'}
    if reason == 'metadata_duration':
        candidate['verification'] = reason
    music, row = worker(store, tmp_path, monkeypatch, f'{artist} - {title}', seconds,
                        {'reason': reason, 'candidates': [candidate]})
    detail = document(reference, title, artist, length)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: detail)
    assert [identity for identity, _, _ in music._pending_identification()] == ['local-file']
    music._identify([('local-file', row)], music._identity_epoch)
    saved = store.tracks.load_local_music(100)['files']['local-file']
    assert saved['identification']['recording_id'] == reference
    assert saved['identification']['acoustid']['score'] == score
    assert saved['identification']['musicbrainz'] == detail
    assert saved['identification']['album'] == 'Album'
    assert music.identity_review('local-file')['match']['recording_id'] == reference
    assert music.catalog['tracks']['local-file']['available']


@pytest.mark.parametrize('title,artist,description,duration,reference,other_version', [
    ('One', 'U2', 'Songs of Surrender version', 216,
     '6042ae0b-fcf2-4890-bc80-9e439fce67fb', 'Live'),
    ('Atacama', 'Audiofly', 'part of “Global Underground: Select 3” DJ-mix', 378,
     '67dcdc42-d267-4ee6-9a09-11aa02454688', 'Unmixed'),
])
@pytest.mark.parametrize('matching_version', [True, False], ids=['matching-version', 'conflicting-version'])
def test_worker_finishes_single_fingerprint_version_comparison(
        store, tmp_path, monkeypatch, title, artist, description, duration,
        reference, other_version, matching_version):
    version = ('Songs Of Surrender' if title == 'One' else 'Mixed') if matching_version else other_version
    evidence = {'reason': 'metadata_pending', 'candidates': [{
        'recording_id': reference, 'acoustid_id': 'single-fingerprint',
        'score': .99, 'confirmable': True, 'title': title, 'artist': artist,
    }]}
    music, _ = worker(store, tmp_path, monkeypatch, f'{artist} - {title} ({version})', duration, evidence)
    detail = {'id': reference, 'title': title, 'artist-credit': [{'name': artist}],
              'disambiguation': description, 'length': duration * 1000}
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: detail)
    seen = set()
    # Drain the work the production scheduler actually requests. The user
    # requires automatic identification, not completion in one helper call.
    while pending := [(identity, row) for identity, row, deadline in music._pending_identification()
                      if deadline is not None and deadline <= music.now()]:
        state = json.dumps(pending, sort_keys=True)
        assert state not in seen, 'Identification work repeated without progress'
        seen.add(state)
        music._identify(pending, music._identity_epoch)
    saved = store.tracks.load_local_music(100)['files']['local-file']
    assert bool(saved.get('identification')) is matching_version
    if matching_version:
        assert saved['identification']['recording_id'] == reference
        assert saved['identification']['verified'] is True
        assert saved['identification']['disambiguation'] == description
        assert music.identity_review('local-file')['match']['recording_id'] == reference
        assert music.catalog['tracks']['local-file']['available']
    else:
        assert saved['identity_evidence']['reason'] == 'ambiguous'


def test_fresh_fingerprint_admission_accepts_six_seconds_on_a_ten_minute_track(monkeypatch):
    monkeypatch.setattr(acoustid, 'lookup', lambda *_args, **_kwargs: [
        FingerprintMatch(MYRTLE, GUY, .9932423, 'Myrtle Avenue', 'Floating Points', 597)])
    evidence = identify.acoustic_evidence('fingerprint', {'duration': 603}, store=SimpleNamespace(settings={}))
    assert evidence['reason'] == 'metadata_pending'
    assert evidence['candidates'][0]['confirmable']
    assert identify.reviewable({**evidence['candidates'][0], 'metadata_status': 'ready',
                                'review_metadata_version': identify.REVIEW_METADATA_VERSION,
                                'musicbrainz_duration': 597}, evidence, duration=603)


def test_tolerance_is_relative_and_rejects_an_excerpt():
    assert identify.durations_agree(597, 603)
    assert identify.durations_agree(458.975, 459)
    assert not identify.durations_agree(334, 603)
    assert not identify.durations_agree(174, 180)
    assert not identify.durations_agree(None, 603)


def test_dazz_uses_filename_and_individual_collaboration_credit(store, tmp_path, monkeypatch):
    detail = document(DAZZ, 'Dazz', 'Taucher & Tandu', 471, 'Faces')
    detail['artist-credit'][0]['joinphrase'] = ' & '
    searches = []
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda title, artist, **_kwargs:
                        searches.append((title, artist)) or [detail])
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: detail)
    music, row = worker(store, tmp_path, monkeypatch, 'Taucher - Dazz', 471,
                        {'reason': 'no_match', 'candidates': [],
                         'fallback': {'metadata_checked': True, 'complete': True}})
    assert list(music._pending_identification())
    music._identify([('local-file', row)], music._identity_epoch)
    saved = store.tracks.load_local_music(100)['files']['local-file']
    assert searches == [('Dazz', 'Taucher')]
    assert saved['identification']['recording_id'] == DAZZ
    assert saved['identification']['artist'] == 'Taucher & Tandu'
    assert 'acoustid' not in saved['identification']


@pytest.mark.parametrize('change', ['artist', 'remix', 'excerpt', 'rejected', 'tie'])
def test_corroboration_does_not_choose_a_conflicting_recording(monkeypatch, change):
    row = {'title': 'Floating Points - Myrtle Avenue', 'duration': 603, 'tagged': False}
    detail = document(MYRTLE, 'Myrtle Avenue', 'Floating Points', 597)
    if change == 'artist':
        detail['artist-credit'] = [{'name': 'Another artist'}]
    elif change == 'remix':
        detail['title'] = 'Myrtle Avenue (DJ Remix)'
    elif change == 'excerpt':
        detail.update(length=334000, disambiguation='DJ-mix excerpt')
    elif change == 'rejected':
        row['rejected_recordings'] = [MYRTLE]
    candidates = [{'recording_id': MYRTLE, 'score': .9499211, 'acoustid_id': GUY, 'duration': 603}]
    if change == 'tie':
        candidates.append({**candidates[0], 'recording_id': EXCERPT})
    evidence = identify.reconsider_evidence({'reason': 'weak_match', 'candidates': candidates}, row)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_kwargs: {**detail, 'id': reference})
    result = identify.resolve_ambiguous_evidence(evidence, row, store=object())
    assert 'identification' not in result


def test_weak_fingerprint_uses_embedded_names_before_filename(monkeypatch):
    row = {'title': 'Myrtle Avenue', 'artist': 'Floating Points', 'file': 'Wrong Artist - Other Song.mp3',
           'duration': 603, 'tagged': True}
    evidence = {'reason': 'weak_match', 'candidates': [
        {'recording_id': MYRTLE, 'acoustid_id': GUY, 'score': .9499211, 'confirmable': True}]}
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs:
                        document(MYRTLE, 'Myrtle Avenue', 'Floating Points', 597))
    assert identify.resolve_ambiguous_evidence(evidence, row, store=object())['identification']['recording_id'] == MYRTLE


@pytest.mark.parametrize('qualifier,matched', [
    ('feat. David Jimenez', True), ('featuring David Jimenez', True),
    ('Live', False), ('Radio Edit', False), ('Stan Kolev Remix', False),
])
def test_featured_performer_is_a_credit_while_recording_versions_still_must_agree(qualifier, matched):
    row = {'title': f'Brown Sabbath - Planet Caravan ({qualifier})', 'duration': 431}
    candidate = {'title': 'Planet Caravan', 'artist': 'Brown Sabbath feat. David Jimenez',
                 'musicbrainz_duration': 431}
    assert (identify.filename_candidate_rank(candidate, row) is not None) == matched


def test_featured_performer_must_be_supported_by_the_candidate_credit():
    row = {'title': 'Brown Sabbath - Planet Caravan (feat. David Jimenez)', 'duration': 431}
    candidate = {'title': 'Planet Caravan', 'artist': 'Brown Sabbath feat. Someone Else',
                 'musicbrainz_duration': 431}
    assert identify.filename_candidate_rank(candidate, row) is None
    assert not fallback._agrees({'title': 'Planet Caravan', 'artist-credit': [
        {'name': 'Brown Sabbath'}, ' feat. ', {'name': 'Someone Else'}]}, {
        'title': 'Planet Caravan (feat. David Jimenez)', 'artist': 'Brown Sabbath'})


@pytest.mark.parametrize('filename,identified', [
    ('unlabeled', True),
    ('Floating Points - Myrtle Avenue', True),
    ('Floating Points - Myrtle Avenue (Live)', False),
    ('Myrtle Avenue (Live)', False),
])
def test_strong_fingerprint_can_name_an_unlabeled_file_but_cannot_erase_a_named_version(
        monkeypatch, filename, identified):
    row = {'title': filename, 'duration': 603, 'tagged': False}
    evidence = {'reason': 'metadata_pending', 'candidates': [
        {'recording_id': MYRTLE, 'acoustid_id': GUY, 'score': .9932423, 'confirmable': True}]}
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs:
                        document(MYRTLE, 'Myrtle Avenue', 'Floating Points', 597))
    result = identify.resolve_evidence(evidence, row, store=object())
    assert bool(result.get('identification')) == identified


def test_youtube_metadata_finds_musicbrainz_without_adopting_catalog_identity(monkeypatch):
    row = {'title': 'Myrtle Avenue', 'file': 'Myrtle Avenue.mp3', 'artist': '', 'duration': 603}
    searches = []
    detail = document(MYRTLE, 'Myrtle Avenue', 'Floating Points', 597)
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda title, artist, **_kwargs:
                        searches.append((title, artist)) or [detail])
    requested = []
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_kwargs:
                        requested.append(reference) or detail)
    youtube = SimpleNamespace(search=lambda query, filter, **options: [{
        'videoId': 'ub0uFRLM8VY', 'title': 'Myrtle Avenue', 'artists': [{'name': 'Floating Points'}],
        'duration_seconds': 603, 'mb_recording_id': EXCERPT}])
    music = SimpleNamespace(store=object(), now=lambda: 100, youtube=lambda: youtube)
    result = fallback.resolve(music, row, {'reason': 'no_match'})
    assert result['identification']['recording_id'] == MYRTLE
    assert requested == [MYRTLE]
    assert searches == [('Myrtle Avenue', 'Floating Points')]
    assert result['identification']['metadata_basis'][0]['video_id'] == 'ub0uFRLM8VY'
    assert 'acoustid' not in result['identification']
    assert 'source_association' not in result


@pytest.mark.parametrize('title,artist,duration', [
    ('Myrtle Avenue (Live)', 'Floating Points', 603),
    ('Myrtle Avenue', 'Other Artist', 603),
    ('Myrtle Avenue', 'Floating Points', 334),
])
def test_youtube_hints_preserve_file_artist_version_and_length(monkeypatch, title, artist, duration):
    row = {'title': 'Floating Points - Myrtle Avenue', 'artist': '', 'duration': 603}
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *_args, **_kwargs: [])
    youtube = SimpleNamespace(search=lambda query, filter, **options: [{
        'videoId': 'ub0uFRLM8VY', 'title': title, 'artists': [{'name': artist}], 'duration_seconds': duration}])
    result = fallback.resolve(SimpleNamespace(store=object(), now=lambda: 100, youtube=lambda: youtube), row,
                              {'reason': 'no_match'})
    assert 'identification' not in result
    assert result['identity_evidence']['fallback']['youtube_hints'] == []
    assert result['identity_evidence']['fallback']['complete']


@pytest.mark.parametrize('title,seconds,accepted', [
    ('ROD MODELL - Psychic Attack', 373, True),
    ('Other Artist - Psychic Attack', 373, False),
    ('ROD MODELL - Psychic Attack (Live)', 373, False),
    ('ROD MODELL - Psychic Attack', 200, False),
])
def test_local_upload_hints_use_the_shared_video_description(title, seconds, accepted):
    from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess

    upload = {'videoId': 'nTPowpLULsw', 'title': title,
              'artists': [{'name': 'AIXELENT', 'id': 'UC-uploader', 'pageType': 'MUSIC_PAGE_TYPE_USER_CHANNEL'}],
              'duration_seconds': seconds, 'videoType': 'MUSIC_VIDEO_TYPE_UGC'}
    client = YouTubeMusicAccess.for_client(
        SimpleNamespace(search=lambda query, filter, **options: [upload] if filter == 'videos' else []))
    progress = {}
    row = {'title': 'Psychic Attack', 'artist': 'Rod Modell', 'duration': 366.106}
    hints = fallback.youtube_names(client, row, [row], progress)
    assert bool(hints) is accepted
    if accepted:
        assert hints == [{'title': 'Psychic Attack', 'artist': 'ROD MODELL'}]
        saved, = progress['youtube_hints']
        assert saved['provider_title'] == title
        assert saved['provider_artists'] == upload['artists']
        assert saved['metadata_basis'] == 'video_title'
        assert saved['artist_browse_id'] is None
        assert 'mb_recording_id' not in saved
    else:
        assert progress['youtube_hints'] == []


@pytest.mark.parametrize('verified', [False, True])
@pytest.mark.parametrize('wrong_credit', [False, True])
@pytest.mark.parametrize('title,artist,upload_title,upload_artist,duration', [
    ('Mirrors - Mixed', 'PRAANA & Dezza & LEVV', 'Mirrors (Mix Cut)', 'PRAANA x Dezza & LEVV', 312),
    ('Mantis', 'John Digweed & Nick Muir & Christian Smith & Wehbba',
     'Mantis (John Digweed & Nick Muir vs. Christian Smith & Wehbba)',
     'John Digweed & Nick Muir & Christian Smith & Wehbba', 450),
])
def test_local_publication_consumes_shared_qualified_credit_matching(
        store, tmp_path, title, artist, upload_title, upload_artist, duration, wrong_credit, verified):
    from yt_playlist.library.local_music import file_revision

    credits = [{'name': name.strip()} for name in upload_artist.split('&')]
    if wrong_credit:
        credits[-1] = {'name': 'Another performer'}
    store.tracks.upsert_track('shared-copy', upload_title, credits[0]['name'],
                              credits=credits, duration_s=duration)
    path = tmp_path / 'controlled local.mp3'
    path.write_bytes(b'Controlled file facts; no fingerprint identification')
    local = {'root': str(tmp_path), 'file': path.name, 'revision': file_revision(path.stat()),
             'title': title, 'artist': artist, 'duration': duration, 'tagged': True}
    if verified:
        local['identification'] = {'verified': True, 'recording_id': '11111111-1111-4111-8111-111111111111',
            'title': title, 'artist': artist, 'artist_credit': [
                {'name': name.strip()} for name in artist.split('&')]}
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
                                     'files': {'local-shared': local}}, 100)
    assert (store.tracks.recording_for_source('local-shared') ==
            store.tracks.recording_for_source('shared-copy')) is not wrong_credit
    saved = store.tracks.load_local_music(100)['files']['local-shared']
    assert bool(saved.get('source_association')) is (not wrong_credit and not verified)
    if not wrong_credit and not verified:
        assert saved['source_association']['basis'] == 'recording_metadata'
    assert bool(saved.get('identification')) is verified


def test_youtube_retry_keeps_completed_searches_and_does_not_mutate_saved_evidence(monkeypatch):
    row = {'title': 'Dazz', 'duration': 471}
    calls = []
    available = [False]
    def search(query, filter, **options):
        calls.append(filter)
        if filter == 'videos' and not available[0]:
            raise IntegrationUnavailable('youtube', 'Disconnected', 1000)
        return []
    music = SimpleNamespace(store=object(), now=lambda: 100, youtube=lambda: SimpleNamespace(search=search))
    first = fallback.resolve(music, row, {'reason': 'no_match'})
    evidence = first['identity_evidence']
    before = deepcopy(evidence)
    assert not evidence['fallback']['complete']
    assert evidence['fallback']['retry_at'] == 1000
    available[0] = True
    result = fallback.resolve(music, row, evidence)
    assert calls == ['songs', 'videos', 'videos', 'songs', 'videos']
    assert evidence == before
    assert result['identity_evidence']['fallback']['complete']


def test_disconnected_metadata_search_waits_without_a_retry_timer(store, tmp_path, monkeypatch):
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *_args, **_kwargs: [])
    music, row = worker(store, tmp_path, monkeypatch, 'Taucher - Dazz', 471, {'reason': 'no_match'})
    music._identify([('local-file', row)], music._identity_epoch)
    assert [(identity, deadline) for identity, _, deadline in music._pending_identification()] == [('local-file', None)]
    music.youtube = lambda: SimpleNamespace(search=lambda *args, **kwargs: [])
    assert [(identity, deadline) for identity, _, deadline in music._pending_identification()] == [('local-file', 0)]
    pending = [(identity, saved) for identity, saved, _ in music._pending_identification()]
    music._identify(pending, music._identity_epoch)
    assert list(music._pending_identification()) == []


def test_saved_user_rejection_is_not_revived():
    evidence = {'reason': 'rejected', 'candidates': [{'recording_id': MYRTLE, 'confirmable': False, 'score': .99}]}
    assert identify.reconsider_evidence(evidence, {'duration': 603}) == evidence
