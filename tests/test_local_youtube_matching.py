"""Catalog references cannot acquire audio, identify files or hide themselves."""
import random
from types import SimpleNamespace

import pytest

from yt_playlist.core import local_source_policy
from yt_playlist.core.activity import Activity
from yt_playlist.library.local_music import LocalMusic, file_revision
from yt_playlist.providers import musicbrainz
from tests.test_playlist_mirroring import MirrorClient


REFERENCE = 'b6e98506-5896-47ba-8a99-af2dd8cebb18'
VIDEO = 'abcdefghijk'


@pytest.fixture
def fingerprint():
    randomizer = random.Random(299)
    return {'algorithm': 'chromaprint-1', 'duration': 180.,
            'values': [randomizer.getrandbits(32) for _ in range(256)]}


@pytest.fixture
def registered(store, tmp_path):
    path = tmp_path / 'Song.mp3'
    path.write_bytes(b'local audio fixture')
    # Deliberately outside automatic metadata tolerance: these tests exercise
    # explicit source review and saved confirmations independently.
    entry = store.tracks.upsert_track(VIDEO, 'Song', 'Artist', 'Album', 185, 1,
                                      thumbnail='https://i.ytimg.com/vi/abcdefghijk/default.jpg')
    youtube_source = store.tracks.track_detail(VIDEO)
    row = {'root': str(tmp_path), 'file': path.name, 'revision': file_revision(path.stat()),
           'title': 'Song', 'artist': 'Artist', 'duration': 180, 'tagged': True,
           'identification': {'verified': True, 'recording_id': REFERENCE, 'title': 'Song', 'artist': 'Artist'}}
    snapshot = {'folders': {str(tmp_path): {'available': True}}, 'files': {'local-file': row}}
    store.tracks.publish_local_music(snapshot, 1)
    return SimpleNamespace(row=row, snapshot=snapshot, youtube_source=youtube_source, entry=entry)


def confirm_youtube_source(store, registered):
    store.tracks.edit_recording_relationships(VIDEO, 'confirm_musicbrainz_recording', now=2,
        reference=REFERENCE, candidate=None, expected_recording=registered.youtube_source['recording_id'])


def test_catalog_references_ignore_saved_checks_and_dismissals(store, registered, fingerprint):
    row = registered.row
    row.pop('identification')
    row['title'] = 'Reference Song'
    video = 'reference01'
    # The retired audio check must not override contradictory current duration.
    store.tracks.upsert_track(video, row['title'], 'Artist', duration_s=185, available=True)
    target = store.tracks.recording_for_source(video)
    row['catalog_audio_checks'] = {video: {'status': 'match', 'revision': row['revision'],
        'recording_id': target, 'local': fingerprint, 'audio': fingerprint}}
    row['dismissed_catalog_videos'] = [video]
    row['identity_evidence'] = {'reason': 'no_match', 'fallback': {'complete': True, 'local_audio': fingerprint,
        'uploads': {video: {'title': row['title'], 'artist': 'Artist', 'audio': fingerprint,
                           'comparison': {'accepted': True}, 'reason': 'matched_audio_no_recording'}}}}
    store.tracks.publish_local_music(registered.snapshot, 2)
    music = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
    review = music.identity_review('local-file')
    assert review['reason'] != 'audio_matched'
    candidate, = review['catalog_candidates']
    assert candidate['video_id'] == video
    assert not {'association', 'audio_check', 'audio_complete'} & candidate.keys()
    original = store.tracks.recording_for_source('local-file')
    for action in ('check_catalog', 'dismiss_catalog', 'confirm_source'):
        assert not music.review_identity('local-file', review['token'], action, video)
    assert store.tracks.recording_for_source('local-file') == original != target
    assert [item['video_id'] for item in LocalMusic(
        store, SimpleNamespace(accepting=False), lambda: False).identity_review('local-file')['catalog_candidates']] == [video]


@pytest.mark.parametrize('action', ['check_catalog', 'dismiss_catalog', 'confirm_source'])
def test_retired_catalog_decisions_are_rejected_by_the_route(store, registered, monkeypatch, action):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        music = app.state.local_music
        before = music.snapshot
        review = music.identity_review('local-file')
        response = client.post(f'/track/local-file/recording-review/{action}',
                               data={'token': review['token'], 'video': VIDEO})
        assert response.status_code == 422
        assert music.snapshot == before


@pytest.mark.parametrize('identified', [False, True])
def test_saved_download_work_is_never_scheduled_again(store, registered, monkeypatch, identified):
    from yt_playlist.providers import acoustid

    row = registered.row
    if not identified:
        row.pop('identification')
    row['catalog_audio_checks'] = {VIDEO: {'status': 'pending', 'revision': row['revision']}}
    row['audio_verification'] = {'complete': False}
    row['identity_evidence'] = {'reason': 'no_match', 'fallback': {'complete': True,
        'uploads': {VIDEO: {'reason': 'no_recording', 'complete': False}}}}
    store.tracks.publish_local_music(registered.snapshot, 2)
    monkeypatch.setattr(acoustid, 'configured', lambda settings: True)
    work = Activity()
    work.close_admission()
    music = LocalMusic(store, work, lambda: False)
    monkeypatch.setattr(music, '_schedule_retry', lambda: None)
    if identified:
        # Post-identification metadata search is allowed; retired remote-audio
        # work must never resume or be mistaken for that catalog read.
        monkeypatch.setattr(music, '_identify_audio', lambda *_args: pytest.fail('Already identified'))
        monkeypatch.setattr(music, 'youtube', lambda: pytest.fail('No remote audio acquisition'))
        monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_kwargs: {
            'id': reference, 'title': 'Song', 'artist-credit': [{'name': 'Artist'}], 'length': 180000})
        pending = [(identity, saved) for identity, saved, _ in music._pending_identification()]
        assert [identity for identity, _ in pending] == ['local-file']
        music._identify(pending, music._identity_epoch)
        music._identify([(identity, saved) for identity, saved, _ in music._pending_identification()],
                        music._identity_epoch)
    else:
        # Completed old misses get the new metadata-only lookup, never the
        # retired download/comparison work saved in the old checkpoint.
        monkeypatch.setattr(music, '_identify_audio', lambda *_args: pytest.fail('Reuse saved fingerprint miss'))
        monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *_args, **_kwargs: [])
        calls = []
        music.youtube = lambda: SimpleNamespace(search=lambda query, filter, **options: calls.append(filter) or [])
        pending = [(identity, saved) for identity, saved, _ in music._pending_identification()]
        assert [identity for identity, _ in pending] == ['local-file']
        music._identify(pending, music._identity_epoch)
        assert calls == ['songs', 'videos', 'songs', 'videos']
        assert music.snapshot['files']['local-file']['identity_evidence']['fallback']['complete']
    assert list(music._pending_identification()) == []


@pytest.mark.parametrize('title,artist', [('Song (Live)', 'Artist'), ('Song (Radio Edit)', 'Artist'),
                                       ('Song (Other remix)', 'Artist'), ('Song', 'Other Artist')])
def test_saved_version_or_credit_conflicts_remain_unresolved(registered, title, artist):
    assert local_source_policy.metadata_conflicts(registered.row, {'title': title, 'artist': artist})


@pytest.mark.parametrize('invalid', [None, 'revision', 'audio', 'provider', 'confirmed'])
def test_existing_source_confirmation_remains_readable_and_reversible(store, registered, fingerprint, invalid):
    row = registered.row
    row.pop('identification')
    store.tracks.publish_local_music(registered.snapshot, 2)
    original = store.tracks.recording_for_source('local-file')
    association = {'video_id': VIDEO, 'recording_id': registered.youtube_source['recording_id'],
        'revision': row['revision'], 'confirmed': True, 'title': 'Song', 'artist': 'Artist',
        'local': fingerprint, 'audio': fingerprint, 'provider': {'title': 'Song', 'artist': 'Artist'}}
    if invalid == 'revision':
        association['revision'] = [0, 0, 0, 0, 0]
    elif invalid == 'audio':
        association['audio'] = {**fingerprint, 'values': [value ^ 0xffffffff for value in fingerprint['values']]}
    elif invalid == 'provider':
        association['provider']['title'] = 'Song (Live)'
    elif invalid == 'confirmed':
        association['confirmed'] = False
    row['source_association'] = association
    store.tracks.publish_local_music(registered.snapshot, 2)
    assert local_source_policy.valid_saved_association(row, association) == (invalid is None)
    if invalid is not None:
        assert store.tracks.recording_for_source('local-file') != registered.youtube_source['recording_id']
        return
    assert store.tracks.recording_for_source('local-file') == registered.youtube_source['recording_id']
    work = Activity()
    work.close_admission()
    music = LocalMusic(store, work, lambda: False)
    review = music.identity_review('local-file')
    assert music.review_identity('local-file', review['token'], 'unlink_source', VIDEO)
    assert store.tracks.recording_for_source('local-file') == original
    review = music.identity_review('local-file')
    assert music.review_identity('local-file', review['token'], 'undo', '')
    assert store.tracks.recording_for_source('local-file') == registered.youtube_source['recording_id']


def test_catalog_review_finds_a_differently_punctuated_version_but_excludes_other_artists_and_cache_only(store):
    from yt_playlist.util.thumbnails import is_placeholder_art

    store.tracks.upsert_track('hirebirds01', "Hire The Birds ((DJ Balduin's Powerdive Mix) [Mixed])",
                              'Tibi Dabo', 'Global Underground 043', 404, 1,
                              thumbnail='https://example.org/real-cover.jpg')
    store.tracks.upsert_track('hirebirds02', 'Hire The Birds (Live)', 'Another Artist', 'Live set', 405, 1)
    store.tracks.upsert_track('hirebirds03', 'Hire The Birds (Different Mix)', 'Tibi Dabo', 'Cached only', 405, 1, library=False)
    candidates = store.tracks.local_catalog_review_candidates(
        [('Hire The Birds (Dj Balduin Powerdive Mix)', 'Tibi Dabo')], 405)
    assert [row['video_id'] for row in candidates] == ['hirebirds01']
    assert candidates[0]['album'] == 'Global Underground 043'
    assert not is_placeholder_art(candidates[0]['thumbnail'])
    assert candidates[0]['reviewed_reference'] is None


@pytest.mark.parametrize('source_choice', ['local_policy', 'local_pin'])
def test_explicit_youtube_recording_review_preserves_mirror_source_choice(store, registered, source_choice):
    account = store.accounts.upsert_account('main', None, True)
    local = store.conn.execute('''SELECT s.id,s.recording_id,r.identity_key FROM track_sources s
        JOIN recordings r ON r.id=s.recording_id WHERE s.local_id='local-file' ''').fetchone()
    entry = (local['id'], local['recording_id'], REFERENCE,
             'local' if source_choice == 'local_policy' else None,
             local['id'] if source_choice == 'local_pin' else None)
    playlist = store.playlists.create_device_playlist('Local song', [entry], account_id=account)
    client = MirrorClient()
    saved = store.playlists.device_playlist(playlist)['entries'][0]
    assert store.playlists.reconcile_mirror(playlist, {account: client}) == 'local_only'
    confirm_youtube_source(store, registered)
    assert store.playlists.reconcile_mirror(playlist, {account: client}) == 'pending_update'
    assert store.playlists.reconcile_mirror(playlist, {account: client}) == 'confirmed'
    assert [row['videoId'] for row in client.playlists['PL_MIRROR_1']['tracks']] == [VIDEO]
    assert store.playlists.playback_plan(playlist) == {'kind': 'local'}
    linked = store.playlists.device_playlist(playlist)['entries'][0]
    assert (linked['id'], linked['track_source_id'], linked['playback_source_policy'], linked['source_pin_id']) == (
        saved['id'], saved['track_source_id'], entry[3], entry[4])


def test_verified_sources_share_display_art_and_refresh_after_correction(store, registered):
    music = LocalMusic(store, SimpleNamespace(), lambda: True)
    assert not music.catalog['tracks']['local-file']['thumbnail']
    confirm_youtube_source(store, registered)
    expected = registered.youtube_source['thumbnail']
    assert music.catalog['tracks']['local-file']['thumbnail'] == expected
    assert next(music.local_tracks())['entry']['thumbnail'] == expected
    assert music.catalog['entries'][0]['thumbnail'] == expected
    assert next(iter(music.catalog['artists'].values()))['entries'][0]['thumbnail'] == expected
    from yt_playlist.library.playback_sources import entry
    assert entry(music, {'local_id': 'local-file', 'thumbnail': None, 'album': None})['thumbnail'] == expected
    local_source = store.conn.execute("SELECT id FROM track_sources WHERE local_id='local-file'").fetchone()[0]
    store.conn.execute('UPDATE track_sources SET playback_preferred=1 WHERE id=?', (local_source,))
    store.conn.commit()
    assert store.charts.registered_album_tracks(['local-file'])[0]['thumbnail'] == expected
    assert store.charts.artist_songs('Artist')[0]['thumbnail'] == expected
    store.metadata_choices.choose(registered.entry, 'thumbnail', 'https://example.org/selected.jpg', now=3)
    assert music.catalog['tracks']['local-file']['thumbnail'] == 'https://example.org/selected.jpg'
    review = store.tracks.recording_relationships(VIDEO)['recording_review']
    store.tracks.edit_recording_relationships(VIDEO, 'unlink_musicbrainz_recording', now=4,
        expected_recording=registered.youtube_source['recording_id'], expected_review=review['id'])
    assert not music.catalog['tracks']['local-file']['thumbnail']


def test_identified_file_requests_a_release_cover_through_the_existing_worker(store, registered):
    from yt_playlist.providers.artwork import Artwork
    from yt_playlist.providers.coverart import CoverResult

    reference = '11111111-1111-4111-8111-111111111111'
    registered.row['identification']['release_references'] = [reference]
    store.tracks.publish_local_music(registered.snapshot, 2)
    jobs = store.enrichment_state.due_artwork_retries(3)
    assert len(jobs) == 1 and jobs[0]['release_ids'] == [reference]
    music = LocalMusic(store, SimpleNamespace(), lambda: True)
    calls = []
    worker = Artwork(store.enrichment_state, store.tracks,
                     lambda releases: calls.append(releases) or CoverResult('found', 'https://example.org/cover.jpg'),
                     CoverResult, now=lambda: 3)
    assert worker.retry_due() == 1
    assert calls == [[reference]]
    assert music.catalog['tracks']['local-file']['thumbnail'] == 'https://example.org/cover.jpg'
    store.tracks.publish_local_music(registered.snapshot, 4)
    assert not store.enrichment_state.due_artwork_retries(5)
    assert music.catalog['tracks']['local-file']['thumbnail'] == 'https://example.org/cover.jpg'
