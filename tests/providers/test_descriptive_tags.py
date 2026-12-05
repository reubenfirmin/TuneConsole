"""Provider boundaries retain native tags/counts and their actual entity scope."""
import pytest

from yt_playlist.providers import discogs, genres, lastfm, musicbrainz


@pytest.mark.parametrize('prior_genres', [None, []], ids=['catalog', 'prior-empty-app'])
def test_lastfm_preserves_multiple_track_tags_counts_and_verified_match(monkeypatch, request, prior_genres):
    if prior_genres is not None:
        monkeypatch.setattr(genres, '_active', genres.build_canon(prior_genres))
        monkeypatch.setattr(genres, '_active_keys', {})
        assert genres.pick_genre(['Metal', 'Ambient']) is None
    # Resolve isolation after reproducing the matcher left by an earlier app.
    request.getfixturevalue('canonical_genre_matcher')
    calls = []

    def get(params):
        calls.append(params['method'])
        return {'track': {
            'name': 'Song', 'mbid': 'recording-id', 'artist': {'name': 'Artist', 'mbid': 'artist-id'},
            'toptags': {'tag': [{'name': 'Metal', 'count': '87'}, {'name': 'Ambient', 'count': '42'},
                                {'name': 'seen live', 'count': '900'}]}}}

    monkeypatch.setattr(lastfm, '_get', get)
    result = lastfm.probe({'title': 'Song', 'artist': 'Artist'}, key='fixture')
    assert calls == ['track.getinfo']
    assert result.fields == {'artist_credits': [
        {'provider': 'musicbrainz', 'id': 'artist-id', 'name': 'Artist'}]}
    assert result.genre_tags == ('Metal', 'Ambient', 'seen live')
    assert len(result.observations) == 1
    tags = result.observations[0].payload()
    assert (tags['scope'], tags['entity_id']) == ('recording', 'recording-id')
    assert tags['value'] == [{'name': 'Metal', 'count': '87'}, {'name': 'Ambient', 'count': '42'},
                              {'name': 'seen live', 'count': '900'}]
    assert tags['match_evidence']['title_artist_match'] is True


def test_lastfm_empty_info_tags_use_exact_track_top_tags(monkeypatch, canonical_genre_matcher):
    calls = []
    def get(params):
        calls.append(params['method'])
        if params['method'] == 'track.getinfo':
            return {'track': {'name': 'Song', 'mbid': 'recording-id',
                'artist': {'name': 'Artist', 'mbid': 'artist-id'}, 'toptags': {'tag': []}}}
        return {'toptags': {'tag': [{'name': 'Metal', 'count': '80'}, {'name': 'Ambient', 'count': '50'}]}}
    monkeypatch.setattr(lastfm, '_get', get)
    result = lastfm.probe({'title': 'Song', 'artist': 'Artist'}, key='fixture')
    assert calls == ['track.getinfo', 'track.gettoptags']
    assert result.genre_tags == ('Metal', 'Ambient')
    assert 'genre' not in result.fields
    assert [(row.scope, row.entity_id) for row in result.observations] == [('recording', 'recording-id')]
    assert result.observations[0].source_path == 'track.gettoptags:toptags'
    assert len(result.observations[0].value) == 2


def test_lastfm_does_not_classify_a_different_autocorrected_track(monkeypatch, canonical_genre_matcher):
    calls = []
    def get(params):
        calls.append(params['method'])
        return {'track': {'name': 'Other Song', 'mbid': 'other-id',
            'artist': {'name': 'Artist'}, 'toptags': {'tag': [{'name': 'Trip Hop', 'count': '20'}]}}}
    monkeypatch.setattr(lastfm, '_get', get)
    result = lastfm.probe({'title': 'Song', 'artist': 'Artist'}, key='fixture')
    assert calls == ['track.getinfo']
    assert 'genre' not in result.fields
    assert result.observations == ()


def test_musicbrainz_recording_enrichment_does_not_use_artist_tags(monkeypatch, canonical_genre_matcher):
    import io
    import json
    from types import SimpleNamespace
    from yt_playlist.integrations.musicbrainz import MusicBrainzIAO
    calls = []
    def get(path, params):
        calls.append(path)
        if path == 'recording':
            return {'recordings': [{'id': 'recording-id', 'title': 'Song', 'score': 100,
                'artist-credit': [{'artist': {'id': 'artist-id', 'name': 'Artist'}}]}]}
        if path.startswith('recording/'):
            return {'id': 'recording-id', 'title': 'Song', 'tags': []}
        return {'id': 'artist-id', 'name': 'Artist',
                'genres': [{'name': 'Metal', 'count': 7}], 'tags': [{'name': 'Ambient', 'count': 3}]}
    def open_request(request, **kwargs):
        from urllib.parse import urlsplit
        path = urlsplit(request.full_url).path.removeprefix('/ws/2/')
        return io.StringIO(json.dumps(get(path, {})))
    monkeypatch.setattr(musicbrainz, '_iao', MusicBrainzIAO(open_fn=open_request,
                        pacer=SimpleNamespace(wait=lambda: None)))
    result = musicbrainz.probe({'title': 'Song', 'artist': 'Artist'})
    assert result.fields.get('genre') is None
    assert all(row.scope == 'recording' for row in result.observations)
    assert 'artist/artist-id' not in calls


def test_discogs_multiple_styles_stay_release_scoped_and_unrelated_hits_are_excluded(monkeypatch, canonical_genre_matcher):
    monkeypatch.setattr(discogs, '_search', lambda query, tok: [
        {'id': 1, 'title': 'Artist - Song', 'style': ['Doom Metal', 'Ambient'], 'genre': ['Rock']},
        {'id': 2, 'title': 'Someone else - Song', 'style': ['House']}])
    result = discogs.probe({'title': 'Song', 'artist': 'Artist'}, tok='fixture')
    assert 'genre' not in result.fields
    assert len(result.observations) == 1
    tags = result.observations[0]
    assert (tags.scope, tags.entity_id) == ('release', '1')
    assert tags.value == [{'name': 'Doom Metal', 'kind': 'style'}, {'name': 'Ambient', 'kind': 'style'},
                          {'name': 'Rock', 'kind': 'genre'}]
