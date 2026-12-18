"""Ordinary matching entry points acquire useful facts once and preserve retries."""
from unittest.mock import Mock

import pytest

from yt_playlist.controllers.recording_evidence import MatchingEvidence
from yt_playlist.controllers.recording_matching import RecordingMatcher
from yt_playlist.controllers.spotify_library import prepare_spotify_library


def recording(title='Song', artist='Canonical', reference='recording', **changes):
    return {'id': reference, 'title': title, 'length': 180000,
            'artist-credit': [{'name': artist, 'artist': {'id': 'artist', 'name': artist}}],
            'releases': [{'id': 'release', 'title': 'Album'}], **changes}


def metadata():
    provider = Mock(spec=['recording_candidates', 'recording_details', 'artist_details',
                          'release_details', 'linked_releases'])
    provider.recording_candidates.return_value = [recording()]
    provider.recording_details.return_value = recording()
    provider.artist_details.return_value = {'id': 'artist', 'name': 'Canonical',
                                            'aliases': [{'name': 'Alias'}]}
    provider.linked_releases.return_value = []
    return provider


def client(*rows):
    youtube = Mock()
    youtube.search.side_effect = lambda query, filter, **options: list(rows) if filter == 'songs' else []
    youtube.get_song.side_effect = lambda video: {
        'videoDetails': {'videoId': video}, 'playabilityStatus': {'status': 'OK'}}
    return youtube


def source(title='Song', **changes):
    return dict(title=title, artist='Alias', duration_s=180, **changes)


def candidate(title='Song', **changes):
    return dict(videoId='upload', title=title, artists=[{'name': 'Canonical'}],
                duration_seconds=180, **changes)


def test_fresh_youtube_candidate_can_use_alias_without_a_preattributed_mbid():
    provider, youtube = metadata(), client(candidate())
    matcher = RecordingMatcher(metadata=provider, retry=lambda operation: operation())
    result = matcher.youtube(source(), youtube)
    assert result['match']['videoId'] == 'upload'
    assert 'mb_recording_id' not in result['match']
    provider.recording_candidates.assert_called_once_with('Song', 'Canonical', album=None, duration_s=180)
    provider.recording_details.assert_called_once_with('recording')
    provider.artist_details.assert_called_once_with('artist')
    provider.release_details.assert_not_called()


def test_successful_normal_match_and_hard_conflicts_make_zero_evidence_requests():
    provider = metadata()
    matcher = RecordingMatcher(metadata=provider, retry=lambda operation: operation())
    assert matcher.youtube({**source(), 'artist': 'Canonical'}, client(candidate()))['match']
    assert not matcher.youtube(source('Song (Live)'), client(candidate()))['match']
    assert not matcher.youtube({**source(), 'duration_s': 300}, client(candidate()))['match']
    assert provider.mock_calls == []


def test_comparison_is_pure_even_when_an_alias_would_help():
    provider = metadata()
    matcher = RecordingMatcher(metadata=provider)
    assert matcher.comparison(source(), candidate(mb_recording_id='recording')) == 'different_performers'
    assert provider.mock_calls == []


def test_evidence_cannot_resolve_existing_ambiguity_or_make_an_unavailable_source_playable():
    provider = metadata()
    matcher = RecordingMatcher(metadata=provider, retry=lambda operation: operation())
    rows = [{**candidate(), 'recording_id': identity, 'videoId': video}
            for identity, video in ((1, 'one'), (2, 'two'))]
    assert matcher.select({**source(), 'artist': 'Canonical'}, [*rows, candidate()])['status'] == 'ambiguous'
    assert not matcher.youtube(source(), client(candidate(isAvailable=False)))['match']
    assert provider.mock_calls == []


def test_a_deferred_rejected_candidate_cannot_replace_a_proven_tie_with_lookup_failure():
    provider = metadata()
    provider.recording_candidates.side_effect = TimeoutError('offline')
    matcher = RecordingMatcher(metadata=provider)
    assert matcher.select(source(), [candidate()])['status'] == 'lookup_failed'
    rows = [{**candidate(), 'artists': [{'name': 'Alias'}], 'recording_id': identity}
            for identity in (1, 2)]
    assert matcher.select(source(), [*rows, candidate()])['status'] == 'ambiguous'
    provider.recording_candidates.assert_called_once()


def test_duplicate_catalog_recordings_do_not_contaminate_provider_source_selection():
    provider = metadata()
    rows = [{'video_id': video, 'recording_id': identity, **source(), 'artist': 'Canonical'}
            for video, identity in (('one', 1), ('two', 2))]
    matcher = RecordingMatcher(rows, metadata=provider, retry=lambda operation: operation())
    wanted = {**source(), 'artist': 'Canonical'}
    assert matcher.catalog(wanted)['status'] == 'ambiguous'
    youtube = client({**candidate(), 'videoId': 'one'})
    assert matcher.youtube(wanted, youtube)['match']['videoId'] == 'one'
    youtube.search.assert_called_once()
    assert provider.mock_calls == []
    assert matcher.catalog(wanted)['status'] == 'ambiguous'
    other = RecordingMatcher(rows, metadata=provider, retry=lambda operation: operation())
    assert other.youtube(wanted, client(candidate('Song (Wrong Remix)')))['status'] == 'ambiguous'


def test_fresh_provider_credits_supersede_an_old_catalog_uploader_description():
    provider = metadata()
    saved = {'video_id': 'upload', 'recording_id': 1, **source(), 'artist': 'Uploader'}
    matcher = RecordingMatcher([saved], metadata=provider, retry=lambda operation: operation())
    wanted = {**source(), 'artist': 'Canonical'}
    assert matcher.youtube(wanted, client(candidate()))['match']['artists'] == [{'name': 'Canonical'}]
    assert saved['artist'] == 'Uploader'
    assert provider.mock_calls == []


def test_importer_batches_repeated_occurrences_and_retains_live_playability():
    provider, youtube = metadata(), client(candidate())
    matcher = RecordingMatcher(metadata=provider, retry=lambda operation: operation())
    owner = Mock()
    owner.matcher.return_value = matcher
    owner.settings.get_setting.return_value = None
    owner.collection.get_saved_albums.return_value = []
    parsed = {'playlists': [{'name': name, 'tracks': [source(), source()]} for name in ('One', 'Two')],
              'albums': []}
    prepared = prepare_spotify_library(parsed, youtube, store=owner)
    rows = [row for playlist in prepared['playlists'] for row in playlist['resolution']]
    assert len(rows) == 4 and all(row['match']['videoId'] == 'upload' for row in rows)
    provider.recording_candidates.assert_called_once()
    provider.artist_details.assert_called_once()
    youtube.get_song.assert_called_once_with('upload')
    before = youtube.search.call_count
    assert matcher.enrich_youtube((source(),), youtube)[next(iter(matcher.pending))]['match']
    assert youtube.search.call_count == before


def test_an_unresolved_occurrence_does_not_replace_an_already_retained_decision():
    from yt_playlist.controllers.spotify_library import enrich_playlist_matches
    from yt_playlist.core.recording_matching import description_key
    row = source()
    key = description_key(row)
    retained = {'source': row, 'status': 'matched', 'match': candidate()}
    pending = {'source': row, 'status': 'unmatched', 'match': None}
    matcher = Mock(pending={key: {}})
    matcher.enrich_youtube.return_value = {key: {'status': 'lookup_failed', 'match': None}}
    enrich_playlist_matches([{'resolution': [retained]}, {'resolution': [pending]}], matcher, client())
    assert retained['status'] == 'matched' and retained['match']
    assert pending['status'] == 'lookup_failed' and pending['match'] is None


def test_distinct_recordings_share_the_same_artist_lookup():
    provider = metadata()
    provider.recording_candidates.side_effect = lambda title, *args, **options: [recording(title, reference=title)]
    provider.recording_details.side_effect = lambda reference: recording(reference, reference=reference)
    matcher = RecordingMatcher(metadata=provider, retry=lambda operation: operation())
    for title in ('One', 'Two'):
        matcher.youtube(source(title), client(candidate(title)), enrich=False)
    decisions = matcher.enrich_youtube((source('One'), source('Two')), client())
    assert all(result['match'] for result in decisions.values())
    assert provider.recording_candidates.call_count == 2
    provider.artist_details.assert_called_once_with('artist')


def test_one_deferred_subject_does_not_stop_independent_matches_and_retry_keeps_completed_facts():
    provider = metadata()
    def search(title, *args, **options):
        if title == 'Offline':
            raise TimeoutError('offline')
        return [recording(title, reference=title)]
    provider.recording_candidates.side_effect = search
    provider.recording_details.side_effect = lambda reference: recording(reference, reference=reference)
    matcher = RecordingMatcher(metadata=provider, retry=lambda operation: operation())
    rows = (source('Offline'), source('Available'))
    for row in rows:
        matcher.youtube(row, client(candidate(row['title'])), enrich=False)
    decisions = matcher.enrich_youtube(rows, client())
    assert [decision['status'] for decision in decisions.values()] == ['lookup_failed', 'matched']
    provider.recording_candidates.side_effect = lambda title, *args, **options: [recording(title, reference=title)]
    decisions = matcher.enrich_youtube(rows, client())
    assert all(decision['match'] for decision in decisions.values())
    assert [call.args[0] for call in provider.recording_candidates.call_args_list] == [
        'Offline', 'Available', 'Offline']
    provider.artist_details.assert_called_once_with('artist')


def test_deferred_evidence_is_retryable_and_a_confirmed_miss_is_shared():
    provider = metadata()
    provider.recording_candidates.side_effect = TimeoutError('offline')
    matcher = RecordingMatcher(metadata=provider, retry=lambda operation: operation())
    youtube = client(candidate())
    assert matcher.youtube(source(), youtube)['status'] == 'lookup_failed'
    provider.recording_candidates.side_effect = None
    assert next(iter(matcher.enrich_youtube((source(),), youtube).values()))['match']
    provider = metadata()
    provider.recording_candidates.return_value = []
    matcher = RecordingMatcher(metadata=provider, retry=lambda operation: operation())
    assert matcher.youtube(source(), youtube)['status'] == 'unmatched'
    assert matcher.youtube(source(), youtube)['status'] == 'unmatched'
    provider.recording_candidates.assert_called_once()


def test_provider_version_conflict_and_mismatched_detail_cannot_supply_alias_proof():
    provider = metadata()
    provider.recording_details.return_value = recording(disambiguation='live version')
    matcher = RecordingMatcher(metadata=provider, retry=lambda operation: operation())
    assert not matcher.youtube(source(), client(candidate()))['match']
    provider.artist_details.assert_not_called()
    provider.recording_candidates.return_value = [recording('Song (Named Remix)')]
    provider.recording_details.return_value = recording('Song (Named Remix)', disambiguation='live version')
    matcher = RecordingMatcher(metadata=provider, retry=lambda operation: operation())
    assert not matcher.youtube(source('Song (Named Remix)'), client(candidate('Song (Named Remix)')))['match']
    provider.artist_details.assert_not_called()
    provider.recording_candidates.return_value = [recording()]
    provider.recording_details.return_value = recording(reference='different-recording')
    matcher = RecordingMatcher(metadata=provider, retry=lambda operation: operation())
    assert matcher.youtube(source(), client(candidate()))['status'] == 'lookup_failed'


def test_provider_corroborated_upload_decoration_is_removed_without_losing_raw_title():
    provider = metadata()
    provider.recording_details.return_value = recording('Song (Named Remix)', genres=[{'name': 'House'}])
    provider.recording_candidates.return_value = [provider.recording_details.return_value]
    provider.release_details.return_value = {'id': 'release', 'title': 'Album',
        'label-info': [{'label': {'name': 'Label'}}]}
    upload = candidate('Song (Named Remix) [House] [Label]', metadata_basis='video_title',
                       provider_title='Canonical - Song (Named Remix) [House] [Label]')
    matcher = RecordingMatcher(metadata=provider, retry=lambda operation: operation())
    result = matcher.youtube({**source('Song (Named Remix)'), 'artist': 'Canonical'}, client(upload))
    assert result['match']['title'] == 'Song (Named Remix)'
    assert result['match']['provider_title'] == upload['provider_title']
    assert upload['title'].endswith('[Label]')
    provider.release_details.assert_called_once_with('release')


def release_payload(title='Album', tracks=('One', 'Two')):
    return {'id': 'release', 'title': title,
            'media': [{'track-count': len(tracks), 'tracks': [
                {'recording': recording(track)} for track in tracks]}]}


def test_source_album_url_and_full_contents_resolve_different_wording_and_edition():
    from yt_playlist.controllers.spotify_library_albums import _resolve_album
    provider, youtube = metadata(), client()
    provider.linked_releases.return_value = ['release']
    provider.release_details.return_value = release_payload()
    youtube.search.return_value = []
    youtube.search.side_effect = lambda query, filter, **options: [
        {'browseId': 'album', 'title': 'Album (Selected by Canonical)', 'artists': [{'name': 'Canonical'}]},
        {'browseId': 'single', 'title': 'Album (Selected by Canonical)', 'artists': [{'name': 'Canonical'}]}]
    youtube.get_album.side_effect = lambda browse: {'title': 'Album', 'artists': [{'name': 'Canonical'}],
        'trackCount': 2 if browse == 'album' else 1,
        'tracks': [candidate(title) for title in (('One', 'Two') if browse == 'album' else ('One',))]}
    evidence = MatchingEvidence(provider)
    source = {'title': 'Album', 'artist': 'Canonical', 'uri': 'spotify:album:ExactSource'}
    selected, candidates = _resolve_album(youtube, source, evidence=evidence)
    assert selected['browse_id'] == 'album'
    assert [row['confident'] for row in candidates] == [True, False]
    _resolve_album(youtube, source, evidence=evidence)
    provider.linked_releases.assert_called_once_with('https://open.spotify.com/album/ExactSource')
    provider.release_details.assert_called_once_with('release')


def test_unidentified_or_incomplete_source_edition_cannot_choose_a_release():
    from yt_playlist.controllers.spotify_library_albums import resolve_album_evidence
    provider, youtube = metadata(), client()
    candidate = {'browse_id': 'album', 'title': 'Album', 'artist_score': 1, 'confident': False}
    source = {'title': 'Album', 'artist': 'Canonical', 'uri': 'spotify:album:Source'}
    assert resolve_album_evidence(youtube, source, [candidate], MatchingEvidence(provider)) is None
    youtube.get_album.assert_not_called()
    provider.linked_releases.return_value = ['release']
    provider.release_details.return_value = release_payload(tracks=('One', 'Two'))
    provider.release_details.return_value['media'][0]['track-count'] = 3
    assert resolve_album_evidence(youtube, source, [candidate], MatchingEvidence(provider)) is None
    youtube.get_album.assert_not_called()


def test_album_evidence_reuses_ordinary_tracklist_reads_and_provider_failure_recovers():
    from yt_playlist.controllers.spotify_library_albums import _resolve_album
    provider, youtube = metadata(), client()
    provider.linked_releases.return_value = ['release']
    provider.release_details.side_effect = TimeoutError('offline')
    youtube.search.side_effect = lambda *args, **options: [
        {'browseId': browse, 'title': 'Album', 'artists': [{'name': 'Canonical'}]}
        for browse in ('album', 'single')]
    youtube.get_album.side_effect = lambda browse: {'artists': [{'name': 'Canonical'}],
        'tracks': [candidate(title) for title in (('One', 'Two') if browse == 'album' else ('One',))]}
    evidence, albums = MatchingEvidence(provider), {}
    source = {'title': 'Album', 'artist': 'Canonical', 'uri': 'spotify:album:Source'}
    with pytest.raises(TimeoutError):
        _resolve_album(youtube, source, evidence=evidence, albums=albums)
    assert youtube.get_album.call_count == 2
    provider.release_details.side_effect = None
    provider.release_details.return_value = release_payload()
    selected, _ = _resolve_album(youtube, source, evidence=evidence, albums=albums)
    assert selected['browse_id'] == 'album'
    assert youtube.get_album.call_count == 2
    provider.linked_releases.assert_called_once()
    assert provider.release_details.call_count == 2


def test_import_composes_the_search_iao_with_alias_and_annotation_proof_and_retains_the_result(store, monkeypatch):
    from tests.conftest import FakeClient
    from tests.test_spotify_library_import import _zip
    from yt_playlist.controllers.youtube.music import YouTubeMusicAccess
    from yt_playlist.library.spotify_library import import_spotify_library
    from yt_playlist.providers import musicbrainz, spotify

    provider = metadata()
    provider.recording_candidates.return_value = [recording('Song (Named Remix)')]
    provider.recording_details.return_value = recording('Song (Named Remix)', genres=[{'name': 'House'}])
    provider.release_details.return_value = {'id': 'release', 'title': 'Album',
        'label-info': [{'label': {'name': 'Label'}}]}
    for method in ('recording_candidates', 'recording_details', 'artist_details', 'release_details'):
        monkeypatch.setattr(musicbrainz, method, getattr(provider, method))
    monkeypatch.setattr(spotify, 'track_metadata', lambda uri: source('Song (Named Remix)'))
    upload = {**candidate('Canonical - Song (Named Remix) [House] [Label]'),
        'videoType': 'MUSIC_VIDEO_TYPE_UGC',
        'artists': [{'name': 'Uploader', 'id': 'UC-uploader', 'pageType': 'MUSIC_PAGE_TYPE_USER_CHANNEL'}]}

    class VideoClient(FakeClient):
        def search(self, query, filter='songs', **options):
            self._catalog[upload['videoId']] = upload
            return [upload] if filter == 'videos' else []

    raw = _zip({'Playlist.json': {'playlists': [{'name': 'Evidence', 'items': [{'track': {
        'trackName': 'Song (Named Remix)', 'artistName': 'Alias', 'albumName': 'Album',
        'trackUri': 'spotify:track:Source'}}]}]}})
    account = store.accounts.upsert_account('Main', None, True)
    native = VideoClient()
    youtube = YouTubeMusicAccess(native)
    report = import_spotify_library(store, raw, youtube, account, 100)
    assert report['tracks_imported'] == 1 and report['tracks_unmatched'] == 0
    saved = store.tracks.track_detail('upload')
    assert saved['title'] == 'Song (Named Remix)' and saved['artist'] == 'Canonical'
    assert saved['mb_recording_id'] is None
    receipt, = store.settings.spotify_transfer_receipts(account).values()
    comparison, = [row for row in receipt['decisions'][0]['comparisons'] if row['reason'] == 'matched']
    assert comparison['provider_title'] == upload['title']
    assert comparison['provider_artists'] == upload['artists']
    calls = list(provider.mock_calls)
    assert import_spotify_library(store, raw, youtube, account, 101)['tracks_imported'] == 0
    assert not native.created and provider.mock_calls == calls
    assert len(store.playlists.get_playlists()) == 1
