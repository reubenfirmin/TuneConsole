"""Recording evidence shared by Spotify, local association and history."""
from unittest.mock import Mock

import pytest

from yt_playlist.core import recording_matching as policy
from yt_playlist.controllers.recording_matching import RecordingMatcher


def song(title='Song', artist='Artist', **facts):
    return dict(title=title, artist=artist, **facts)


def youtube_client():
    client = Mock()
    client.get_song.side_effect = lambda video: {
        'videoDetails': {'videoId': video}, 'playabilityStatus': {'status': 'OK'}}
    return client


@pytest.mark.parametrize('left,right', [
    (song('Rooms - Mixed'), song('Rooms (Mixed)')),
    (song('Rooms - Mixed'), song('Rooms (Mix Cut)')),
    (song('Rooms', version='Mix Cut'), song('Rooms (Mixed)')),
    (song('Car - Patrice Bäumel Remix'), song('Car (Patrice Baumel Remix)')),
    (song(artist='Pig&Dan'), song(artist='Pig & Dan')),
    (song(artist='µ-Ziq'), song(artist='U-Ziq')),
    (song(artist='M/A/R/R/S'), song(artist='MARRS')),
    (song(artist='The Chemical Brothers'), song(artist='Chemical Brothers')),
    (song(artist='I.Zen'), song(artist='IZen')),
    (song('Wave (R.A.F. Edit Mix)'), song('Wave (RAF Edit Mix)')),
    (song('Primitive Love - Pt. 1'), song('Primitive Love Pt1')),
    (song(artist='Medeski, Martin & Wood', album='Uninvisible'),
     song(artist='Medeski Martin & Wood', album='Uninvisible')),
    (song('Song - Original 1993 Mix'), song('Song (Remastered 2010)')),
    (song('Berg - Monks', 'Berg'), song('Monks', 'Berg')),
    (song('Enjoy the Silence - Single Mix', 'Depeche Mode', duration_s=257.333),
     song('Enjoy the Silence', 'Depeche Mode', duration_s=256)),
    (song(artist='Audiofly', duration_s=300),
     song(artists=[dict(name='Audiofly'), dict(name='Patrice Bäumel')], duration_s=301)),
])
def test_corroborated_descriptions_agree_and_are_catalog_searchable(left, right):
    right = dict(right, recording_id=17, identity_key='known', video_id='upload')
    assert policy.agrees(left, right) and policy.agrees(right, left)
    assert RecordingMatcher([right]).catalog(left)['match']['recording_id'] == 17


@pytest.mark.parametrize('left,right,reason', [
    (song('Song - Named Remix'), song('Song'), 'different_title_or_version'),
    (song('Song - One Remix'), song('Song - Another Remix'), 'different_title_or_version'),
    (song('Song (Mixed)'), song('Song (Unmixed)'), 'different_title_or_version'),
    (song('Song (Mix Cut)'), song('Song'), 'different_title_or_version'),
    (song('Song (Mix Cut)'), song('Song (Unmixed)'), 'different_title_or_version'),
    (song('Song (Live)'), song('Song'), 'different_title_or_version'),
    (song('Primitive Love Pt1'), song('Primitive Love Pt2'), 'different_title_or_version'),
    (song('Primitive Love Pt2'), song('Primitive Love Pt II (1994) [slowed down]'),
     'different_title_or_version'),
    (song('Song - Single Mix'), song('Song'), 'different_title_or_version'),
    (song('Song - Single Mix', duration_s=180), song('Song - Radio Edit', duration_s=180),
     'different_title_or_version'),
    (song('My Red Hot Car', 'Squarepusher', duration_s=282),
     song('My Red Hot Car', 'Squarepusher', duration_s=260), 'different_duration'),
    (song(artist='One'), song(artist='Two'), 'different_performers'),
    (song(artist='&ME'), song(artist='ME'), 'different_performers'),
    (song(artist='Audiofly'), song(artist='Audiofly & Patrice Bäumel'), 'different_performers'),
    (song('Talk Talk', 'Talk'), song('Talk', 'Talk'), 'different_title_or_version'),
    (song('Original Nuttah'), song('Nuttah'), 'different_title_or_version'),
])
def test_conflicts_and_missing_support_stay_distinct(left, right, reason):
    assert not policy.agrees(left, right)
    assert policy.comparison(left, right) == reason


def test_parenthesized_complete_performer_credit_is_not_a_remix_name():
    credits = [{'name': name} for name in ('John Digweed', 'Nick Muir', 'Christian Smith', 'Wehbba')]
    source = song('Mantis (John Digweed & Nick Muir vs. Christian Smith & Wehbba)',
                  'John Digweed', artists=credits, duration_s=449.32)
    candidate = song('Mantis', artists=credits, duration_s=450,
                     recording_id=7, identity_key='mantis', video_id='upload')
    assert RecordingMatcher([candidate]).catalog(source)['match']['recording_id'] == 7
    for suffix in ('John Digweed & Nick Muir vs. Christian Smith & Another Artist',
                   'John Digweed & Nick Muir vs. Christian Smith & Wehbba Remix'):
        assert not RecordingMatcher([candidate]).catalog({**source, 'title': f'Mantis ({suffix})'})['match']


def test_collaboration_credit_and_mixed_excerpt_keep_all_performers_and_duration():
    source = song('Mirrors - Mixed', 'PRAANA', duration_s=311.612,
                  artists=[{'name': name} for name in ('PRAANA', 'Dezza', 'LEVV')])
    candidate = song('Mirrors (Mix Cut)', duration_s=312, video_id='excerpt', recording_id=8,
                     artists=[{'name': 'PRAANA x Dezza'}, {'name': 'LEVV'}])
    assert RecordingMatcher([candidate]).catalog(source)['match']['recording_id'] == 8
    for changed in ({'title': 'Mirrors'}, {'duration_s': 363},
                    {'artists': [{'name': 'PRAANA x Another'}, {'name': 'LEVV'}]}):
        assert not RecordingMatcher([{**candidate, **changed}]).catalog(source)['match']


def test_aliases_are_evidence_and_do_not_merge_distinct_canonical_recordings():
    wanted = song(artist='Known alias')
    rows = [song(artist='Canonical name', recording_id=n, identity_key=str(n), video_id=str(n),
                 duration_s=180, album='Album') for n in (1, 2)]
    matcher = RecordingMatcher(rows, {'known alias': 'canonical name'})
    assert matcher.catalog(wanted)['status'] == 'ambiguous'
    assert matcher.catalog(wanted, youtube=True)['status'] == 'ambiguous'
    assert RecordingMatcher(rows[:1], matcher.aliases).catalog(wanted)['match']['recording_id'] == 1


def test_unavailable_upload_is_removed_before_ambiguity_but_missing_duration_is_not_zero():
    wanted = song()
    available = dict(videoId='good', **song())
    result = policy.select(wanted, [dict(available, videoId='gone', isAvailable=False), available], youtube=True)
    assert result['match']['videoId'] == 'good'
    assert policy.select(wanted, [dict(available, isAvailable=False)], youtube=True)['status'] == 'unavailable'
    assert policy.agrees(wanted, song(duration_s=180))
    assert not policy.agrees(wanted, song(duration_s=180), require_duration=True)


def test_source_album_selects_one_recording_even_with_multiple_upload_descriptions():
    rows = [dict(recording_id=1, video_id=video, **song(album='Single')) for video in ('a', 'b')]
    rows.append(dict(recording_id=2, video_id='c', **song(album='Album')))
    result = RecordingMatcher(rows).catalog(song(album='Single'), youtube=True)
    assert result['match']['recording_id'] == 1
    assert RecordingMatcher(rows).catalog(song(), youtube=True)['status'] == 'ambiguous'


def test_history_can_identify_a_recording_with_an_unavailable_audio_source():
    row = dict(recording_id=7, identity_key='known', video_id='gone', available=False, **song())
    matcher = RecordingMatcher([row])
    assert matcher.catalog(song())['match']['recording_id'] == 7
    assert matcher.catalog(song(), youtube=True)['status'] == 'unavailable'


def test_equivalent_provider_uploads_need_release_and_duration_support():
    rows = [dict(videoId=video, **song(album='Album', duration_s=180)) for video in ('a', 'b')]
    assert policy.select(song(), rows, youtube=True)['status'] == 'matched'
    assert policy.select(song(), [dict(row, album='') for row in rows], youtube=True)['status'] == 'ambiguous'


def test_measured_source_supports_equivalent_uploads_without_a_release():
    rows = [dict(videoId=video, **song(duration_s=seconds))
            for video, seconds in [('a', 180), ('b', 181)]]
    assert policy.select(song(duration_s=180), rows, youtube=True)['match']['videoId'] == 'a'
    # Source selection must never collapse two separate canonical identities.
    canonical = [dict(row, recording_id=index) for index, row in enumerate(rows, 1)]
    assert policy.select(song(duration_s=180), canonical, youtube=True)['status'] == 'ambiguous'


def test_every_upload_in_an_equivalence_group_must_agree_with_every_other():
    # Both outer durations agree with the source and middle upload, but not
    # with each other. Row order must not turn that conflict into equivalence.
    from itertools import permutations
    rows = [dict(videoId=str(seconds), **song(duration_s=seconds)) for seconds in (180, 177, 183)]
    for ordered in permutations(rows):
        assert policy.select(song(duration_s=180), ordered, youtube=True)['status'] == 'ambiguous'


def test_returned_evidence_explains_rejections_without_claiming_musicbrainz_identity():
    result = policy.select(song(duration_s=180), [song('Song (Live)', duration_s=180, videoId='live'),
                                                song(duration_s=300, videoId='long')], youtube=True)
    assert result['match'] is None
    assert [row['reason'] for row in result['comparisons']] == ['different_title_or_version', 'different_duration']
    assert all('mbid' not in row for row in result['comparisons'])


@pytest.mark.parametrize('title,seconds,matched', [
    ('Artist - Song (Named Remix)', 180, True),
    ('Other Artist - Song (Named Remix)', 180, False),
    ('Artist - Song (Other Remix)', 180, False),
    ('Artist - Song (Named Remix) (Live)', 180, False),
    ('Artist - Song (Named Remix)', 210, False),
    ('Artist - Song (Named Remix)', None, False),
    ('Artist - Song (Named Remix) [House]', 180, False),
])
def test_user_upload_title_supplies_performer_without_treating_channel_as_artist(title, seconds, matched):
    original = {'title': title, 'videoId': 'upload', 'videoType': 'MUSIC_VIDEO_TYPE_UGC',
                'artists': [{'name': 'Uploader channel', 'id': 'UC-channel',
                             'pageType': 'MUSIC_PAGE_TYPE_USER_CHANNEL'}],
                'duration_seconds': seconds}
    from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
    from types import SimpleNamespace
    described, = YouTubeMusicAccess(SimpleNamespace(search=lambda *a, **kw: [original])).search('Song')
    wanted = song('Song (Named Remix)', duration_s=180)
    result = policy.select(wanted, [described], youtube=True)
    assert bool(result['match']) == matched
    assert described['provider_title'] == title
    assert described['provider_artists'] == original['artists']
    assert original['artists'][0]['name'] == 'Uploader channel'
    assert 'mb_recording_id' not in described
    assert described['artists'] == [{'name': title.split(' - ')[0]}]


def test_official_performer_credits_cannot_be_replaced_by_a_video_title_prefix():
    from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
    from types import SimpleNamespace
    original = {'title': 'Artist - Song', 'videoId': 'official', 'videoType': 'MUSIC_VIDEO_TYPE_ATV',
                'artists': [{'name': 'Other Artist', 'pageType': 'MUSIC_PAGE_TYPE_ARTIST'}],
                'duration_seconds': 180}
    described, = YouTubeMusicAccess(SimpleNamespace(search=lambda *a, **kw: [original])).search('Song')
    assert described['title'] == original['title'] and described['artists'] == original['artists']
    assert not policy.select(song(duration_s=180), [described], youtube=True)['match']


def test_video_search_uses_attributed_upload_title_and_preserves_raw_evidence():
    # Public Videos response captured 2026-12-04 for the unresolved Spotify row.
    upload = {'videoId': 'nTPowpLULsw', 'title': 'ROD MODELL - Psychic Attack',
              'artists': [{'name': 'AIXELENT', 'id': 'UC-uploader',
                           'pageType': 'MUSIC_PAGE_TYPE_USER_CHANNEL'}],
              'duration_seconds': 373, 'videoType': 'MUSIC_VIDEO_TYPE_UGC'}
    client = youtube_client()
    client.search.side_effect = lambda query, filter, **options: [upload] if filter == 'videos' else []
    wanted = song('Psychic Attack', 'Rod Modell', duration_s=366.106)
    from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
    result = RecordingMatcher(retry=lambda call: call()).youtube(wanted, YouTubeMusicAccess(client))
    assert result['match']['videoId'] == 'nTPowpLULsw'
    assert result['match']['artists'] == [{'name': 'ROD MODELL'}]
    assert result['match']['provider_title'] == upload['title']
    assert result['match']['provider_artists'] == upload['artists']
    assert 'mb_recording_id' not in result['match']
    assert upload['artists'][0]['name'] == 'AIXELENT'


def test_catalog_precedes_provider_and_one_operation_reuses_searches():
    client = youtube_client()
    row = dict(video_id='saved', recording_id=3, identity_key='known', **song())
    matcher = RecordingMatcher([row], retry=lambda call: call())
    assert matcher.youtube(song(), client)['match']['videoId'] == 'saved'
    client.search.assert_not_called()
    client.search.return_value = []
    unknown = song('Missing')
    assert matcher.youtube(unknown, client)['status'] == 'unmatched'
    calls = client.search.call_count
    assert matcher.youtube(unknown, client)['status'] == 'unmatched'
    assert client.search.call_count == calls


def test_stale_catalog_source_falls_back_to_playable_upload_without_repeating_bad_source():
    client = youtube_client()
    client.get_song.side_effect = lambda video: {'videoDetails': {'videoId': video},
        'playabilityStatus': {'status': 'UNPLAYABLE' if video == 'gone' else 'OK'}}
    client.search.return_value = [dict(videoId='good', **song(duration_s=180))]
    saved = dict(video_id='gone', recording_id=3, available=True, **song(duration_s=180))
    matcher = RecordingMatcher([saved], retry=lambda call: call())
    result = matcher.youtube(song(duration_s=180), client)
    assert result['match']['videoId'] == 'good'
    assert next(row for row in result['comparisons'] if row['video_id'] == 'gone')['reason'] == 'unavailable'
    assert matcher.youtube(song(duration_s=180), client)['match']['videoId'] == 'good'
    assert [call.args[0] for call in client.get_song.call_args_list] == ['gone', 'good']
    assert saved['available'] is True


@pytest.mark.parametrize('payload', [
    {}, {'playabilityStatus': {'status': 'LOGIN_REQUIRED'}}, {'playabilityStatus': {'status': 'ERROR'}},
    {'playabilityStatus': {'status': 'OK'}, 'videoDetails': {'videoId': 'different'}},
])
def test_unconfirmed_source_lookup_is_retryable_instead_of_admitting_a_video(payload):
    client = youtube_client()
    client.search.return_value = [dict(videoId='found', **song())]
    client.get_song.side_effect = None
    client.get_song.return_value = payload
    matcher = RecordingMatcher(retry=lambda call: call())
    assert matcher.youtube(song(), client)['status'] == 'lookup_failed'
    client.get_song.return_value = {'playabilityStatus': {'status': 'OK'},
                                  'videoDetails': {'videoId': 'found'}}
    assert matcher.youtube(song(), client)['match']['videoId'] == 'found'


def test_unidentified_existing_playlist_cannot_authorize_duplicate_creation():
    with pytest.raises(ValueError, match='unidentified'):
        RecordingMatcher().same_playlist([song()], [song('[Deleted video]', '')])
    assert not policy.select(song('[Deleted video]'), [dict(videoId='gone', **song('[Deleted video]'))],
                             youtube=True)['match']


def test_failed_search_is_not_a_completed_miss_and_video_fallback_keeps_version():
    client = youtube_client()
    matcher = RecordingMatcher(retry=lambda call: call())
    client.search.side_effect = RuntimeError('offline')
    wanted = song('Song - Named Remix')
    assert matcher.youtube(wanted, client)['status'] == 'lookup_failed'
    def search(query, filter, **options):
        return [dict(videoId='right', **wanted)] if filter == 'videos' else []
    client.search.side_effect = search
    assert matcher.youtube(wanted, client)['match']['videoId'] == 'right'


def test_quoted_alternative_does_not_allow_youtube_to_replace_the_spelling():
    client = youtube_client()
    def search(query, filter, **options):
        if query == '"Psylocity" Artist' and filter == 'songs' and options.get('ignore_spelling'):
            return [dict(videoId='right', **song('Psylocity'))]
        return [dict(videoId='wrong', **song('Psychology'))]
    client.search.side_effect = search
    match = RecordingMatcher(retry=lambda call: call()).youtube(song('Psylocity'), client)
    assert match['match']['videoId'] == 'right'


def test_base_title_search_recovers_nested_versions_without_accepting_the_original():
    wanted = song('The Few - Ben Lukas Boysen Remix - Radio Edit Instrumental',
                  'Douglas Greed', duration_s=218.032)
    client = youtube_client()
    original = dict(videoId='wrong', **song('The Few', 'Douglas Greed', duration_s=342))
    correct = dict(videoId='right', **wanted)
    client.search.side_effect = lambda query, filter, **options: (
        [original, correct] if query == '"The Few" Douglas Greed' and filter == 'songs'
        else [original])
    decision = RecordingMatcher(retry=lambda call: call()).youtube(wanted, client)
    assert decision['match']['videoId'] == 'right'


def test_source_album_tracklist_recovers_an_omitted_song_and_preserves_guest_credits():
    client = youtube_client()
    client.search.side_effect = lambda query, filter, **options: [dict(browseId='album', **song('Album'))] if filter == 'albums' else []
    client.get_album.return_value = dict(title='Album', artists=[dict(name='Artist')], tracks=[
        dict(videoId='found', title='Song', duration_seconds=180)])
    wanted = song(album='Album', duration_s=180)
    result = RecordingMatcher(retry=lambda call: call()).youtube(wanted, client)
    assert result['match']['videoId'] == 'found'
    assert result['match']['artists'] == [dict(name='Artist')]


def test_quoted_album_can_recover_after_an_earlier_album_search_fails():
    client = youtube_client()
    def search(query, filter, **options):
        if filter != 'albums':
            return []
        if not query.startswith('"'):
            raise RuntimeError('temporary lookup failure')
        return [dict(browseId='album', **song('Album'))]
    client.search.side_effect = search
    client.get_album.return_value = dict(title='Album', artists=[dict(name='Artist')], tracks=[
        dict(videoId='found', title='Song', duration_seconds=180)])
    result = RecordingMatcher(retry=lambda call: call()).youtube(song(album='Album'), client)
    assert result['match']['videoId'] == 'found'


def test_playlist_comparison_preserves_occurrences_and_different_edits():
    a, b = song('A'), song('B')
    assert policy.same_playlist([a, a, b], [b, a, a])
    assert not policy.same_playlist([a, a, b], [b, b, a])
    assert not policy.same_playlist([song('A (Mixed)')], [a])


def provider_recording(reference='original', *, length=486000, **changes):
    return {'id': reference, 'title': 'Supersede', 'length': length,
            'artist-credit': [{'name': 'Carbon Based Lifeforms',
                              'artist': {'id': 'cbl', 'name': 'Carbon Based Lifeforms'}}],
            'releases': [{'title': 'Interloper'}], 'disambiguation': '',
            'relations': [{'type': 'performance', 'direction': 'forward',
                           'attributes': [], 'work': {'id': 'work'}}], **changes}


def test_documented_alias_is_checked_against_its_own_recording_and_not_saved_globally():
    wanted = song('Dematerializer', 'Dmt', album='DMT', duration_s=444.36,
                  artists=[{'name': 'Dmt'}, {'name': 'Michio Baba'}])
    candidate = song('Dematerializer', 'Digital Mystery Tour', album='DMT Express', duration_s=445,
                     mb_recording_id='lead', recording_id=2504, video_id='existing')
    metadata = Mock()
    metadata.recording_details.return_value = provider_recording('lead', title='Dematerializer', length=439000,
        **{'artist-credit': [{'name': 'Digital Mystery Tour',
                             'artist': {'id': 'dmt', 'name': 'Digital Mystery Tour'}}],
           'releases': [{'title': 'D.M.T. Express'}]})
    metadata.artist_details.return_value = {'id': 'dmt', 'name': 'Digital Mystery Tour',
                                            'aliases': [{'name': 'DMT'}]}
    matcher = RecordingMatcher([candidate], {'dmt': 'dmt'}, metadata=metadata)
    assert matcher.catalog(wanted)['match']['recording_id'] == 2504
    assert matcher.same_playlist([wanted], [candidate])
    assert matcher.aliases['dmt'] == 'dmt'
    metadata.recording_details.assert_called_once_with('lead')
    metadata.artist_details.assert_called_once_with('dmt')
    assert not matcher.same_playlist([wanted], [dict(candidate, album='Unrelated release')])
    assert not matcher.same_playlist([wanted], [dict(candidate, title='Dematerializer (Live)')])


def test_provider_failure_is_retryable_and_does_not_become_a_completed_alias_miss():
    wanted = song(artist='Alias', album='Album', duration_s=180)
    candidate = song(artist='Canonical', album='Album', duration_s=180,
                     mb_recording_id='lead', recording_id=3)
    metadata = Mock()
    metadata.recording_details.side_effect = TimeoutError('offline')
    matcher = RecordingMatcher([candidate], metadata=metadata)
    assert matcher.catalog(wanted)['status'] == 'lookup_failed'
    with pytest.raises(TimeoutError):
        matcher.same_playlist([wanted], [candidate])
    metadata.recording_details.side_effect = None
    metadata.recording_details.return_value = provider_recording('lead', title='Song', length=180000,
        **{'artist-credit': [{'name': 'Canonical', 'artist': {'id': 'artist', 'name': 'Canonical'}}],
           'releases': [{'title': 'Album'}]})
    metadata.artist_details.return_value = {'id': 'artist', 'name': 'Canonical', 'aliases': [{'name': 'Alias'}]}
    assert matcher.catalog(wanted)['match']['recording_id'] == 3


def test_a_provider_search_lead_cannot_hide_a_conflicting_recording_disambiguation():
    wanted = song('Supersede', 'Carbon Based Lifeforms', album='Interloper', duration_s=486)
    assert not policy.corroborates(wanted, provider_recording(disambiguation='live version'))


def test_original_and_corroborated_remaster_skip_a_playlist_without_linking_audio_identities():
    wanted = song('Supersede', 'Carbon Based Lifeforms', album='Interloper', duration_s=499.2)
    existing = dict(wanted, duration_s=486, recording_id=1833, mb_recording_id='original')
    original = provider_recording()
    remaster = provider_recording('remaster', length=499000, disambiguation='24 bit stem remaster')
    metadata = Mock()
    metadata.recording_details.side_effect = {'original': original, 'remaster': remaster}.__getitem__
    metadata.recording_candidates.return_value = [{'id': 'remaster'}]
    matcher = RecordingMatcher([existing], metadata=metadata)
    assert matcher.catalog(wanted)['status'] == 'unmatched'
    assert matcher.same_playlist([wanted], [existing])
    assert not matcher.same_playlist([wanted, wanted], [existing])
    assert matcher.catalog(wanted)['status'] == 'unmatched'
    assert existing['recording_id'] == 1833
    assert matcher.same_playlist([wanted], [existing])
    metadata.recording_candidates.assert_called_once_with('Supersede', 'Carbon Based Lifeforms',
                                                         album='Interloper', duration_s=499.2)


def test_an_explicitly_different_playlist_does_not_wait_for_unrelated_alias_evidence():
    metadata = Mock()
    metadata.recording_details.side_effect = TimeoutError('offline')
    left = [song('A', 'Alias'), song('B - Named Remix')]
    right = [song('A', 'Artist', mb_recording_id='lead'), song('B')]
    assert not RecordingMatcher(metadata=metadata).same_playlist(left, right)
    metadata.recording_details.assert_not_called()


@pytest.mark.parametrize('changes', [
    {'disambiguation': ''}, {'disambiguation': 'remastered live performance'},
    {'disambiguation': 'remastered radio edit'}, {'length': None}, {'length': 260000},
    {'releases': [{'title': 'Other album'}]}, {'title': 'Supersede (Instrumental)'},
    {'artist-credit': [{'name': 'Someone Else', 'artist': {'id': 'other', 'name': 'Someone Else'}}]},
    {'relations': []},
    {'relations': [{'type': 'performance', 'direction': 'forward', 'attributes': ['partial'],
                    'work': {'id': 'work'}}]},
    {'relations': [{'type': 'performance', 'direction': 'forward', 'attributes': [],
                    'work': {'id': 'other'}}]},
])
def test_same_work_or_remaster_label_cannot_override_conflicting_source_facts(changes):
    wanted = song('Supersede', 'Carbon Based Lifeforms', album='Interloper', duration_s=499.2)
    existing = dict(wanted, duration_s=486)
    remaster = provider_recording('remaster', length=499000, disambiguation='24 bit stem remaster')
    assert not policy.playlist_remaster_equivalent(wanted, existing, {**remaster, **changes}, provider_recording())
