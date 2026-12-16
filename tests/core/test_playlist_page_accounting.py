"""Strict page accounting never converts an upstream parser omission into membership proof."""
from copy import deepcopy

import pytest

from tests.test_saved_album_snapshot import _production_client
from yt_playlist.integrations.youtube_music_errors import LibrarySnapshotError, PlaylistBrowseShell
from yt_playlist.controllers.youtube.playlist_snapshot import is_complete_playlist


def item(video='song', *, deleted=False):
    text = 'Song deleted' if deleted else video
    return {'musicResponsiveListItemRenderer': {
        'musicItemRendererDisplayPolicy': 'MUSIC_ITEM_RENDERER_DISPLAY_POLICY_GREY_OUT',
        'flexColumns': [{'musicResponsiveListItemFlexColumnRenderer': {
            'text': {'runs': [{'text': text}]}}}],
        'playlistItemData': {'videoId': video},
    }}


def token(value):
    return {'continuationItemRenderer': {'continuationEndpoint': {
        'continuationCommand': {'token': value}}}}


def first(contents, count=0):
    header = {'title': {'runs': [{'text': 'Fixture playlist'}]},
              'thumbnail': {'musicThumbnailRenderer': {'thumbnail': {'thumbnails': []}}},
              'subtitle': {'runs': [{'text': 'Playlist'}, {'text': ' • '}, {'text': 'Artist'}]},
              'secondSubtitle': {'runs': [{'text': f'{count} songs'}]},
              'buttons': [{}, {'musicPlayButtonRenderer': {
                  'playNavigationEndpoint': {'watchEndpoint': {'playlistId': 'PL'}}}}]}
    return {'contents': {'twoColumnBrowseResultsRenderer': {
        'tabs': [{'tabRenderer': {'content': {'sectionListRenderer': {'contents': [
            {'musicResponsiveHeaderRenderer': header}]}}}}],
        'secondaryContents': {'sectionListRenderer': {'contents': [
            {'musicPlaylistShelfRenderer': {'contents': contents}}]}}}}}


def page(contents):
    return {'onResponseReceivedActions': [{'appendContinuationItemsAction': {
        'continuationItems': contents}}]}


@pytest.mark.parametrize('signed_out', [False, True])
def test_initial_metadata_only_browse_is_distinct_from_auth_failure(signed_out):
    shell = {'responseContext': {'mainAppWebResponseContext': {'loggedOut': signed_out}},
             'trackingParams': 'context', 'microformat': {}}
    client, _ = _production_client([shell])
    with pytest.raises(LibrarySnapshotError) as error:
        client.get_playlist('PL', limit=None)
    assert isinstance(error.value, PlaylistBrowseShell) is not signed_out


def test_verified_empty_playlist_avoids_upstream_empty_token_index_error():
    response = first([])
    before = deepcopy(response)
    client, _ = _production_client([response])
    result = client.get_playlist('PL', limit=None)
    assert result['tracks'] == [] and is_complete_playlist(result)
    assert result['_readAudit'] == {'pages': 1, 'raw_items': 0, 'omitted': 0,
                                    'unidentified': 0, 'exhausted': True}
    assert response == before


def test_playback_substitution_preserves_the_original_playlist_video():
    from ytmusicapi.navigation import PLAY_BUTTON

    row = item('original')['musicResponsiveListItemRenderer']
    target = row
    for field in PLAY_BUTTON:
        target = target.setdefault(field, {})
    target['playNavigationEndpoint'] = {'watchEndpoint': {'videoId': 'playable'}}
    client, _ = _production_client([first([{'musicResponsiveListItemRenderer': row}], count=1)])
    result = client.get_playlist('PL', limit=None)
    assert result['tracks'][0]['videoId'] == 'playable'
    assert result['tracks'][0]['playlistVideoId'] == 'original'
    assert is_complete_playlist(result)


def substituted_item(original='6skzbCSIu0E', playable='wXf74ROtwJk', handle='9750BB53E158A2E4'):
    """Identity-bearing fields from the captured Stay Calm / Ties row (2026-12-04)."""
    from ytmusicapi.navigation import PLAY_BUTTON

    wrapped = item(playable)
    row = wrapped['musicResponsiveListItemRenderer']
    row['playlistItemData']['playlistSetVideoId'] = handle
    target = row
    for field in PLAY_BUTTON:
        target = target.setdefault(field, {})
    target['playNavigationEndpoint'] = {'watchEndpoint': {'videoId': playable}}
    row['menu'] = {'menuRenderer': {
        'topLevelButtons': [{'likeButtonRenderer': {
            'target': {'videoId': original}, 'likeStatus': 'INDIFFERENT'}}],
        'items': [{'menuServiceItemRenderer': {'serviceEndpoint': {'playlistEditEndpoint': {
            'actions': [{'action': 'ACTION_REMOVE_VIDEO', 'setVideoId': handle,
                         'removedVideoId': playable}]}}}}]}}
    return wrapped


def test_saved_identity_survives_substitution_of_both_playback_and_playlist_item():
    response = first([substituted_item()], count=1)
    before = deepcopy(response)
    client, _ = _production_client([response])
    detail = client.get_playlist('PL', limit=None)
    track = detail['tracks'][0]
    assert track['videoId'] == 'wXf74ROtwJk'
    assert track['playlistVideoId'] == '6skzbCSIu0E'
    assert track['playlistEditVideoId'] == 'wXf74ROtwJk'
    assert track['setVideoId'] == '9750BB53E158A2E4'
    assert response == before
    assert is_complete_playlist(detail)


def test_saved_substitution_identity_is_per_occurrence_across_continuations():
    client, _ = _production_client([
        first([substituted_item(handle='first'), token('next')], count=3),
        page([substituted_item(original='different-original', handle='second'),
              substituted_item(handle='repeat')]),
    ])
    tracks = client.get_playlist('PL', limit=None)['tracks']
    assert [t['playlistVideoId'] for t in tracks] == [
        '6skzbCSIu0E', 'different-original', '6skzbCSIu0E']
    assert [t['videoId'] for t in tracks] == ['wXf74ROtwJk'] * 3
    assert [t['setVideoId'] for t in tracks] == ['first', 'second', 'repeat']


def test_conflicting_saved_identity_evidence_cannot_certify_a_playlist():
    wrapped = substituted_item()
    wrapped['musicResponsiveListItemRenderer']['playlistItemData']['videoId'] = 'third-video'
    client, _ = _production_client([first([wrapped], count=1)])
    with pytest.raises(LibrarySnapshotError):
        client.get_playlist('PL', limit=None)


def test_missing_rating_target_does_not_invent_an_original_for_a_substitute():
    wrapped = substituted_item()
    del wrapped['musicResponsiveListItemRenderer']['menu']['menuRenderer']['topLevelButtons']
    client, _ = _production_client([first([wrapped], count=1)])
    track = client.get_playlist('PL', limit=None)['tracks'][0]
    assert track['playlistVideoId'] == track['videoId'] == 'wXf74ROtwJk'


@pytest.mark.parametrize('conflict', ['rating', 'removal'])
def test_conflicting_targets_on_one_occurrence_do_not_certify_membership(conflict):
    wrapped = substituted_item()
    menu = wrapped['musicResponsiveListItemRenderer']['menu']['menuRenderer']
    if conflict == 'rating':
        menu['topLevelButtons'].append({'likeButtonRenderer': {'target': {'videoId': 'unrelated'}}})
    else:
        duplicate = deepcopy(menu['items'][0])
        duplicate['menuServiceItemRenderer']['serviceEndpoint']['playlistEditEndpoint'][
            'actions'][0]['removedVideoId'] = 'unrelated'
        menu['items'].append(duplicate)
    client, _ = _production_client([first([wrapped], count=1)])
    with pytest.raises(LibrarySnapshotError):
        client.get_playlist('PL', limit=None)


def test_removal_uses_the_provider_edit_target_after_saved_membership_normalization():
    client, bridge = _production_client([first([substituted_item()], count=1),
                                         {'status': 'STATUS_SUCCEEDED'}])
    track = client.get_playlist('PL', limit=None)['tracks'][0]
    client.remove_playlist_items('PL', [{**track, 'videoId': track['playlistVideoId']}])
    request = bridge.calls[-1]
    assert request[1]['actions'] == [{'action': 'ACTION_REMOVE_VIDEO',
        'removedVideoId': 'wXf74ROtwJk', 'setVideoId': '9750BB53E158A2E4'}]
    assert track['videoId'] == 'wXf74ROtwJk' and track['playlistVideoId'] == '6skzbCSIu0E'


def test_saved_sequence_removes_and_orders_substituted_repeated_occurrences():
    from yt_playlist.controllers.youtube.playlist_mutation import restore_playlist_sequence

    original = substituted_item(handle='first')
    repeat = substituted_item(handle='repeat')
    other = substituted_item(original='other', playable='other', handle='other')
    initial = first([original, other, repeat], count=3)
    removed = first([original, other], count=2)
    ordered = first([other, original], count=2)
    client, bridge = _production_client([
        initial, initial, {'status': 'STATUS_SUCCEEDED'}, removed,
        {'status': 'STATUS_SUCCEEDED'}, ordered,
    ])
    result = restore_playlist_sequence(client, 'PL', ['other', '6skzbCSIu0E'],
                                       saved_membership=True)
    assert result.complete and result.confirmed_vids == ('other', '6skzbCSIu0E')
    edits = [body['actions'] for url, body in bridge.calls if '/edit_playlist' in url]
    assert edits[0] == [{'action': 'ACTION_REMOVE_VIDEO', 'removedVideoId': 'wXf74ROtwJk',
                         'setVideoId': 'repeat'}]
    assert len(edits) == 2


def test_explicit_zero_count_allows_music_empty_shelf_message():
    client, _ = _production_client([first([{'messageRenderer': {'text': {'runs': [
        {'text': 'No saved episodes'}]}}}], count=0)])
    result = client.get_playlist('SE', limit=None)
    assert is_complete_playlist(result)
    assert result['_readAudit']['raw_items'] == 0


def test_notice_cannot_explain_missing_tracks_from_nonempty_header():
    client, _ = _production_client([first([{'messageRenderer': {}}], count=1)])
    with pytest.raises(LibrarySnapshotError):
        client.get_playlist('PL', limit=None)


@pytest.mark.parametrize('count', [0, 1])
def test_saved_episodes_empty_state_requires_explicit_zero_header(count):
    response = first([], count=count)
    shelf = response['contents']['twoColumnBrowseResultsRenderer']['secondaryContents'][
        'sectionListRenderer']['contents'][0]['musicPlaylistShelfRenderer']
    del shelf['contents']
    shelf['emptyState'] = {'messageRenderer': {'text': {'runs': [{'text': 'Empty episodes'}]}}}
    client, _ = _production_client([response])
    if count:
        with pytest.raises(LibrarySnapshotError):
            client.get_playlist('SE', limit=None)
    else:
        result = client.get_playlist('SE', limit=None)
        assert is_complete_playlist(result)
        assert result['_readAudit']['raw_items'] == 0


@pytest.mark.parametrize('count', [0, 1])
def test_empty_message_beside_track_shelf_requires_explicit_zero_count(count):
    response = first([], count=count)
    section = response['contents']['twoColumnBrowseResultsRenderer']['secondaryContents']['sectionListRenderer']
    del section['contents'][0]['musicPlaylistShelfRenderer']['contents']
    section['contents'].append({'messageRenderer': {'text': {'runs': [{'text': 'Empty list'}]}}})
    client, _ = _production_client([response])
    if count:
        with pytest.raises(LibrarySnapshotError):
            client.get_playlist('PL', limit=None)
    else:
        result = client.get_playlist('PL', limit=None)
        assert is_complete_playlist(result)
        assert result['_readAudit']['raw_items'] == 0


def test_deleted_only_continuation_does_not_stop_before_the_next_page():
    client, bridge = _production_client([
        first([token('one')], count=2),
        page([item('deleted', deleted=True), token('two')]),
        page([item('unidentified')]),
    ])
    result = client.get_playlist('PL', limit=None)
    assert len(bridge.calls) == 3
    assert result['_readAudit'] == {'pages': 3, 'raw_items': 2, 'omitted': 1,
                                    'unidentified': 1, 'exhausted': True}
    assert len(result['tracks']) == 1
    assert not is_complete_playlist(result)


@pytest.mark.parametrize('continuation', [
    {}, {'onResponseReceivedActions': []},
    page(None), page([{'unknownRenderer': {}}]),
    page([token('one')]),
    {'error': {'code': 404}},
    (404, {'error': {'code': 404, 'message': 'Missing continuation'}}),
])
def test_missing_malformed_or_repeated_pages_cannot_certify_completeness(continuation):
    from yt_playlist.controllers.youtube.playlist_snapshot import playlist_if_present
    client, _ = _production_client([first([token('one')], count=0), continuation])
    with pytest.raises(LibrarySnapshotError):
        playlist_if_present(client, 'PL')


def test_unknown_header_count_does_not_hide_a_parser_omission():
    client, _ = _production_client([first([item('deleted', deleted=True)], count=1)])
    result = client.get_playlist('PL', limit=None)
    result['trackCount'] = None
    assert result['_readAudit']['omitted'] == 1
    assert not is_complete_playlist(result)


def test_diagnostics_never_contain_private_response_values():
    client, _ = _production_client([first([token('PRIVATE_TOKEN')]),
                                   page([{'unknownRenderer': {'secret': 'PRIVATE_TITLE'}}])])
    with pytest.raises(LibrarySnapshotError) as error:
        client.get_playlist('PL', limit=None)
    assert 'PRIVATE_' not in str(error.value)
