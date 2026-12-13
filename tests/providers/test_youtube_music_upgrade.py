"""Exercise application entry points affected by ytmusicapi 1.12.4 changes."""
from copy import deepcopy

import pytest

from tests.core.test_playlist_page_accounting import first
from tests.providers.test_youtube_music_search import ARTIST, VIDEO, credit, renderer
from yt_playlist.controllers.youtube.music import YouTubeMusicAccess
from yt_playlist.integrations.youtube_music_errors import YouTubeMusicError
from yt_playlist.integrations.youtube_music_sdk import BridgeClient, STUB_AUTH
from yt_playlist.controllers.youtube.playlist_mutation import restore_playlist_sequence
from yt_playlist.controllers.youtube.playlist_writes import add_items


@pytest.mark.parametrize('endpoint', ['watchEndpoint', 'watchPlaylistEndpoint'])
def test_artist_reads_retain_songs_after_a_headerless_promotion(endpoint):
    raw = {'header': {'musicImmersiveHeaderRenderer': {
        'title': {'runs': [{'text': 'Artist'}]},
        'subscriptionButton': {'subscribeButtonRenderer': {'channelId': 'UCartist', 'subscribed': False}},
        'startRadioButton': {'buttonRenderer': {'navigationEndpoint': {
            endpoint: {'playlistId': 'RADIO'}}}}}},
        'contents': {'singleColumnBrowseResultsRenderer': {'tabs': [{'tabRenderer': {'content': {
            'sectionListRenderer': {'contents': [
                {'musicCarouselShelfRenderer': {'contents': []}},
                {'musicShelfRenderer': {
                    'title': {'runs': [{'text': 'Songs', 'navigationEndpoint': {
                        'browseEndpoint': {'browseId': 'VLSONGS'}}}]},
                    'contents': [renderer(title='Psychic Attack', credits=[credit('Rod Modell', role=ARTIST)])]}}
            ]}}}}]}}}
    sdk = BridgeClient(STUB_AUTH)
    sdk._send_request = lambda *args, **kwargs: deepcopy(raw)
    result = YouTubeMusicAccess(sdk).get_artist('UCartist')
    assert result['name'] == 'Artist' and result['radioId'] == 'RADIO'
    assert result['songs']['browseId'] == 'VLSONGS'
    assert result['songs']['results'][0]['title'] == 'Psychic Attack'


@pytest.mark.parametrize('position', [0, 2])
@pytest.mark.parametrize('limit', [10, None])
def test_playlist_reads_find_play_controls_in_any_header_position(position, limit):
    raw = first([renderer(title='Psychic Attack', credits=[credit('Rod Modell', role=ARTIST)])], count=1)
    header = raw['contents']['twoColumnBrowseResultsRenderer']['tabs'][0]['tabRenderer'][
        'content']['sectionListRenderer']['contents'][0]['musicResponsiveHeaderRenderer']
    play = header['buttons'][1]
    header['buttons'] = [{}, {}]
    header['buttons'].insert(position, play)
    sdk = BridgeClient(STUB_AUTH)
    sdk._send_request = lambda *args, **kwargs: deepcopy(raw)
    result = YouTubeMusicAccess(sdk).get_playlist('PL', limit=limit)
    assert result['id'] == 'PL'
    assert [row['videoId'] for row in result['tracks']] == [VIDEO]
    assert result['tracks'][0]['title'] == 'Psychic Attack'


def test_localized_filtered_search_ignores_other_categories():
    raw = {'contents': {'sectionListRenderer': {'contents': [
        {'musicShelfRenderer': {'title': {'runs': [{'text': category}]},
                                'contents': [renderer(title=title)]}}
        for category, title in [('Canciones', 'Wrong category'), ('Vídeos', 'ROD MODELL - Psychic Attack')]
    ]}}}
    sdk = BridgeClient(STUB_AUTH, language='es')
    sdk._send_request = lambda *args, **kwargs: deepcopy(raw)
    result, = YouTubeMusicAccess(sdk).search('Psychic Attack', filter='videos')
    assert result['title'] == 'Psychic Attack'
    assert result['artists'] == [{'name': 'ROD MODELL'}]


@pytest.mark.parametrize('operation', ['addition', 'undo'])
def test_occurrence_writers_preserve_repeated_tracks_through_the_actual_sdk(operation):
    sdk = BridgeClient(STUB_AUTH)
    videos, requests = [], []

    def send(endpoint, body, *args, **kwargs):
        assert endpoint == 'browse/edit_playlist'
        requests.append(deepcopy(body))
        videos.extend(action['addedVideoId'] for action in body['actions'])
        return {'status': 'STATUS_SUCCEEDED'}

    sdk._send_request = send
    sdk.get_playlist = lambda *args, **kwargs: {
        'id': 'PL', 'tracks': [{'videoId': video, 'setVideoId': str(index)}
                               for index, video in enumerate(videos)]}
    access = YouTubeMusicAccess(sdk)
    wanted = ['a', 'a', 'b']
    if operation == 'addition':
        assert add_items(access, 'PL', wanted, prior_tracks=[]) == (3, [])
    else:
        assert restore_playlist_sequence(access, 'PL', wanted).complete
    assert videos == wanted
    assert all(action['dedupeOption'] == 'DEDUPE_OPTION_SKIP'
               for request in requests for action in request['actions'])


def test_sdk_rejects_repeated_additions_without_dispatching_or_leaking_its_exception():
    sdk = BridgeClient(STUB_AUTH)
    sdk._send_request = lambda *args, **kwargs: pytest.fail('Invalid additions must not be dispatched')
    with pytest.raises(YouTubeMusicError) as error:
        YouTubeMusicAccess(sdk).add_playlist_items('PL', ['a', 'a'])
    assert type(error.value) is YouTubeMusicError
    assert error.value.__cause__ is None
