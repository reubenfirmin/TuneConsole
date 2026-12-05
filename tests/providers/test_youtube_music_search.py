"""Exercise the SDK boundary using reduced raw search captures from 2026-12-04."""
import ast
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from yt_playlist.core import recording_matching
from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.integrations.youtube_music_sdk import BridgeClient, STUB_AUTH
from yt_playlist.library import local_identification_fallback
from yt_playlist.util.music_catalog import song


CHANNEL = 'MUSIC_PAGE_TYPE_USER_CHANNEL'
ARTIST = 'MUSIC_PAGE_TYPE_ARTIST'
VIDEO = 'nTPowpLULsw'


def credit(name='A I X E L E N T', identity='UCG_vyNTWBZKTJA1wZIQEZkg', role=CHANNEL):
    run = {'text': name}
    if identity is not None:
        endpoint = {'browseId': identity}
        if role is not None:
            endpoint['browseEndpointContextSupportedConfigs'] = {
                'browseEndpointContextMusicConfig': {'pageType': role}}
        run['navigationEndpoint'] = {'browseEndpoint': endpoint}
    return run


def renderer(*, title='ROD MODELL - Psychic Attack', credits=None, video_type='MUSIC_VIDEO_TYPE_UGC'):
    watch = {'watchEndpoint': {'videoId': VIDEO, 'watchEndpointMusicSupportedConfigs': {
        'watchEndpointMusicConfig': {'musicVideoType': video_type}}}}
    runs = [*(credits if credits is not None else [credit()]), {'text': ' • '}, {'text': '6:13'}]
    return {'musicResponsiveListItemRenderer': {
        'flexColumns': [{'musicResponsiveListItemFlexColumnRenderer': {'text': {'runs': [
            {'text': title, 'navigationEndpoint': watch}]}}},
            {'musicResponsiveListItemFlexColumnRenderer': {'text': {'runs': runs}}}],
        'overlay': {'musicItemThumbnailOverlayRenderer': {'content': {'musicPlayButtonRenderer': {
            'playNavigationEndpoint': watch}}}},
        'playlistItemData': {'videoId': VIDEO}}}


def captured_access(row, entry='shelf'):
    shelf = {'title': {'runs': [{'text': 'Videos'}]}, 'contents': [row]}
    responses = []
    if entry == 'top':
        raw = row['musicResponsiveListItemRenderer']
        section = {'musicCardShelfRenderer': {
            'title': raw['flexColumns'][0]['musicResponsiveListItemFlexColumnRenderer']['text'],
            'subtitle': {'runs': [{'text': 'Video'}, {'text': ' • '},
                                 *raw['flexColumns'][1]['musicResponsiveListItemFlexColumnRenderer']['text']['runs']]},
            'onTap': raw['overlay']['musicItemThumbnailOverlayRenderer']['content'][
                'musicPlayButtonRenderer']['playNavigationEndpoint']}}
    elif entry == 'continuation':
        following = deepcopy(shelf)
        shelf['contents'] = [renderer(title='Unrelated')]
        shelf['continuations'] = [{'nextContinuationData': {'continuation': 'next'}}]
        section = {'musicShelfRenderer': shelf}
        responses.append({'continuationContents': {'musicShelfContinuation': following}})
    else:
        section = {'musicShelfRenderer': shelf}
    responses.insert(0, {'contents': {'sectionListRenderer': {'contents': [section]}}})
    sdk = BridgeClient(STUB_AUTH)
    pending = iter(responses)
    sdk._send_request = lambda *args, **kwargs: deepcopy(next(pending))
    return YouTubeMusicAccess(sdk)


@pytest.mark.parametrize('entry', ['shelf', 'top', 'continuation'])
def test_raw_uploader_role_survives_every_search_entry(entry):
    rows = captured_access(renderer(), entry).search('Psychic Attack', filter=None if entry == 'top' else 'videos')
    result = rows[-1]
    assert result['title'] == 'Psychic Attack'
    assert result['artists'] == [{'name': 'ROD MODELL'}]
    assert result['uploaders'] == [{'name': 'A I X E L E N T', 'id': 'UCG_vyNTWBZKTJA1wZIQEZkg',
                                    'pageType': CHANNEL}]
    assert result['provider_title'] == 'ROD MODELL - Psychic Attack'
    assert result['provider_artists'] == result['uploaders']
    assert result['duration_seconds'] == 373
    assert result['unclassified_credits'] == []
    assert 'performer_ids' not in result and 'artist_browse_id' not in result


@pytest.mark.parametrize('role', [ARTIST, None, 'MUSIC_PAGE_TYPE_UNKNOWN'])
@pytest.mark.parametrize('video_type', ['MUSIC_VIDEO_TYPE_UGC', 'MUSIC_VIDEO_TYPE_ATV'])
def test_video_kind_cannot_replace_artist_or_unspecified_roles(role, video_type):
    raw = renderer(credits=[credit('Other performer', role=role)], video_type=video_type)
    result, = captured_access(raw).search('Psychic Attack', filter='videos')
    assert result['title'] == 'ROD MODELL - Psychic Attack'
    assert 'metadata_basis' not in result
    assert result['uploaders'] == []
    destination = result['artists'] if role == ARTIST else result['unclassified_credits']
    assert destination[0]['name'] == 'Other performer'
    assert not recording_matching.select(
        {'title': 'Psychic Attack', 'artist': 'Rod Modell', 'duration_s': 366.106}, [result], youtube=True)['match']


def test_unlinked_credit_stays_unclassified_beside_a_genuine_performer():
    # The Songs capture includes this exact unlinked/linked collaboration.
    runs = [credit('Alisha Chinoy', identity=None), {'text': ' & '},
            credit('Vinod Rathod', 'UCj1Nclm1w3-Dj7vlhBTaeUw', ARTIST)]
    result, = captured_access(renderer(title='I Am Sixteen', credits=runs)).search('I Am Sixteen', filter='videos')
    assert [row['name'] for row in result['artists']] == ['Vinod Rathod']
    assert result['unclassified_credits'] == [{'name': 'Alisha Chinoy', 'id': None}]
    assert result['provider_artists'][0] == result['unclassified_credits'][0]


@pytest.mark.parametrize('title,seconds,matched', [
    ('ROD MODELL - Psychic Attack', 373, True),
    ('Other Artist - Psychic Attack', 373, False),
    ('ROD MODELL - Psychic Attack (Named Remix)', 373, False),
    ('ROD MODELL - Psychic Attack (Live)', 373, False),
    ('ROD MODELL - Psychic Attack', 480, False),
    ('ROD MODELL - Psychic Attack', None, False),
])
def test_integrated_descriptions_preserve_recording_evidence(title, seconds, matched):
    result, = captured_access(renderer(title=title)).search('Psychic Attack', filter='videos')
    result['duration_seconds'] = seconds
    if seconds is None:
        result.pop('duration')
    wanted = {'title': 'Psychic Attack', 'artist': 'Rod Modell', 'duration_s': 366.106}
    decision = recording_matching.select(wanted, [result], youtube=True)
    assert bool(decision['match']) is matched
    assert decision['comparisons'][0]['uploaders'] == result['uploaders']


def test_local_metadata_replay_retains_attribution_and_named_version():
    result, = captured_access(renderer(title='ROD MODELL - Psychic Attack (Named Remix)')).search(
        'Psychic Attack', filter='videos')
    normalized = song(result)
    replayed = recording_matching.youtube_row(normalized)
    for field in ('provider_title', 'provider_artists', 'metadata_basis', 'uploaders', 'unclassified_credits'):
        assert replayed[field] == result[field]
    assert replayed['title'] == 'Psychic Attack (Named Remix)'
    progress = {}
    client = SimpleNamespace(search=lambda query, filter, **options: [result] if filter == 'videos' else [])
    options = [{'title': replayed['title'], 'artist': 'Rod Modell'}]
    expected = [{'title': replayed['title'], 'artist': 'ROD MODELL'}]
    assert local_identification_fallback.youtube_names(client, {'duration': 373}, options, progress) == expected
    client.search = lambda *args, **kwargs: pytest.fail('Completed local searches must be replayed')
    assert local_identification_fallback.youtube_names(client, {'duration': 373}, options, progress) == expected
    assert progress['youtube_hints'][0]['uploaders'] == result['uploaders']


def test_sdk_imports_and_private_requests_stay_inside_the_integration():
    root = Path(__file__).resolve().parents[2] / 'src' / 'yt_playlist'
    violations = []
    public = {'yt_playlist.integrations.youtube_music', 'yt_playlist.integrations.youtube_music_access',
              'yt_playlist.integrations.youtube_music_errors'}
    for path in root.rglob('*.py'):
        if path.parent == root / 'integrations':
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            imports = ([item.name for item in node.names] if isinstance(node, ast.Import) else
                       [node.module or ''] if isinstance(node, ast.ImportFrom) else [])
            for name in imports:
                if (name.split('.')[0] == 'ytmusicapi' or
                        name.startswith('yt_playlist.integrations.youtube_music_') and name not in public):
                    violations.append(f'{path.relative_to(root)}:{node.lineno}: {name}')
            if isinstance(node, ast.Attribute) and node.attr in {'_send_request', '_check_auth'}:
                violations.append(f'{path.relative_to(root)}:{node.lineno}: {node.attr}')
    assert violations == []
