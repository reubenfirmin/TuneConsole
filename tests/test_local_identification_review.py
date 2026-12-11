"""Independent checks for informed local recording review."""

from types import SimpleNamespace

import pytest

from yt_playlist.library import local_filename_formats, local_identification, local_music
from yt_playlist.providers import musicbrainz


def test_ambiguous_named_candidates_show_available_version_details(monkeypatch):
    references = ('11111111-1111-4111-8111-111111111111',
                  '22222222-2222-4222-8222-222222222222')
    evidence = {
        'reason': 'ambiguous',
        'candidates': [
            {'recording_id': reference, 'title': 'Same song', 'artist': 'Same artist',
             'score': score, 'confirmable': True}
            for reference, score in zip(references, (.99, .97))
        ],
    }

    def details(reference, *, store):
        assert store is marker
        version = 'studio recording' if reference == references[0] else 'live performance'
        return {'id': reference, 'title': 'Same song',
                'artist-credit': [{'name': 'Same artist'}],
                'disambiguation': version,
                'releases': [{'title': 'Studio album' if reference == references[0] else 'Concert album'}]}

    marker = object()
    monkeypatch.setattr(musicbrainz, 'recording_details', details)

    assert local_identification.review_metadata_pending(evidence)
    described = local_identification.describe_candidates(evidence, store=marker)['identity_evidence']
    assert [candidate.get('disambiguation') for candidate in described['candidates']] == [
        'studio recording', 'live performance',
    ]
    assert [candidate.get('releases') for candidate in described['candidates']] == [
        ['Studio album'], ['Concert album'],
    ]
    assert all(local_identification.reviewable(candidate, described) for candidate in described['candidates'])
    assert not local_identification.review_metadata_pending(described)


def test_same_named_candidates_without_distinguishing_details_cannot_be_confirmed(monkeypatch):
    candidates = [
        {'recording_id': reference, 'title': 'Same song', 'artist': 'Same artist', 'confirmable': True}
        for reference in ('studio', 'live')
    ]
    evidence = {'reason': 'ambiguous', 'candidates': candidates}
    assert not any(local_identification.reviewable(candidate, evidence) for candidate in candidates)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **kwargs: {
        'id': reference, 'title': 'Same song', 'artist-credit': [{'name': 'Same artist'}],
    })
    described = local_identification.describe_candidates(evidence, store=object())['identity_evidence']
    assert not any(local_identification.reviewable(candidate, described) for candidate in described['candidates'])
    assert not local_identification.review_metadata_pending(described)


def test_different_named_candidates_still_fetch_length_and_release_details(monkeypatch):
    candidates = [
        {'recording_id': reference, 'title': title, 'artist': 'Same artist', 'confirmable': True}
        for reference, title in (('studio', 'Song'), ('live', 'Song (Live)'))
    ]
    evidence = {'reason': 'ambiguous', 'candidates': candidates}
    assert not any(local_identification.reviewable(candidate, evidence) for candidate in candidates)
    assert local_identification.review_metadata_pending(evidence)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **kwargs: {
        'id': reference, 'title': 'Song' if reference == 'studio' else 'Song (Live)',
        'artist-credit': [{'name': 'Same artist'}], 'length': 181000,
        'releases': [{'title': 'Album', 'date': '2004-03-01'}],
    })
    described = local_identification.describe_candidates(evidence, store=object())['identity_evidence']
    assert all(local_identification.reviewable(candidate, described) for candidate in described['candidates'])
    assert not local_identification.review_metadata_pending(described)
    assert all(candidate['musicbrainz_duration'] == 181 and candidate['year'] == '2004'
               and candidate['releases'] == ['Album'] for candidate in described['candidates'])


def test_verified_identification_keeps_release_choices_and_recording_year(monkeypatch):
    reference = '11111111-1111-4111-8111-111111111111'
    recording = {
        'id': reference, 'title': 'Song', 'artist-credit': [{'name': 'Artist'}],
        'length': 180000, 'first-release-date': '1999-03-02',
        'releases': [
            {'id': 'early', 'title': 'Original album', 'date': '1999-03-02'},
            {'id': 'later', 'title': 'Greatest hits', 'date': '2011-04-05'},
        ],
    }
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: recording)
    match, reason = local_identification._verified_recording(reference, {
        'duration': 180, 'title': 'Song', 'file': 'Song.mp3', 'tagged': False,
    }, store=object())
    assert reason is None
    assert match['year'] == '1999'
    assert match['first_release_date'] == '1999-03-02'
    assert match['release_details'] == [
        {'id': 'early', 'title': 'Original album', 'date': '1999-03-02'},
        {'id': 'later', 'title': 'Greatest hits', 'date': '2011-04-05'},
    ]
    assert match['release_references'] == ['early', 'later']
    assert 'album' not in match


def test_saved_identification_completes_metadata_without_changing_its_audio_decision(monkeypatch):
    reference = '11111111-1111-4111-8111-111111111111'
    old = {'recording_id': reference, 'title': 'Song', 'artist': 'Artist',
           'verified': True, 'matcher': 'musicbrainz-confirmed-v1',
           'album': 'Former only album', 'release_reference': 'old',
           'release_references': ['old']}
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: {
        'id': reference, 'first-release-date': '2002', 'releases': [
            {'id': 'a', 'title': 'Album A', 'date': '2002'},
            {'id': 'b', 'title': 'Album B', 'date': '2005'},
        ],
    })
    refreshed = local_identification.complete_verified_metadata(old, store=object())
    assert {key: refreshed[key] for key in ('recording_id', 'title', 'artist', 'verified', 'matcher')} == {
        key: old[key] for key in ('recording_id', 'title', 'artist', 'verified', 'matcher')}
    assert refreshed['year'] == '2002'
    assert refreshed['release_references'] == ['a', 'b']
    assert 'album' not in refreshed and 'release_reference' not in refreshed


def test_saved_named_candidates_refresh_without_changing_the_match(monkeypatch):
    from urllib.error import HTTPError

    evidence = {'reason': 'ambiguous', 'candidates': [
        {'recording_id': 'old', 'title': 'Song', 'artist': 'Artist', 'confirmable': True,
         'metadata_status': 'ready', 'releases': ['Old album'], 'score': .98},
    ]}
    assert local_identification.review_metadata_pending(evidence)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: (
        {'id': 'old', 'title': 'Song', 'artist-credit': [{'name': 'Artist'}], 'length': 180000}))
    described = local_identification.describe_candidates(evidence, store=object())
    assert set(described) == {'identity_evidence'}
    assert described['identity_evidence']['reason'] == 'ambiguous'
    assert described['identity_evidence']['candidates'][0]['score'] == .98
    assert not local_identification.review_metadata_pending(described['identity_evidence'])

    def unavailable(*_args, **_kwargs):
        raise HTTPError('fixture', 404, 'Not found', None, None)

    monkeypatch.setattr(musicbrainz, 'recording_details', unavailable)
    described = local_identification.describe_candidates(evidence, store=object())['identity_evidence']
    assert not local_identification.review_metadata_pending(described)
    assert not local_identification.reviewable(described['candidates'][0], described)


def test_comparison_explains_conflicting_titles_artists_and_duration():
    file = {'title': 'Hire the Birds (DJ Balduin Powerdive mix)', 'artist': 'Tibi Dabo', 'duration': 180}
    candidate = {'title': 'Narrow (Ataman live remix)', 'artist': 'Luigi Gori', 'musicbrainz_duration': 190}
    assert local_identification.candidate_comparison(candidate, file) == [
        'The title differs from this file.', 'The artist name differs from this file.',
        'This recording is 10 seconds longer than the file.',
    ]
    assert local_identification.candidate_comparison({**file, 'musicbrainz_duration': 180}, file) == []
    described = {**candidate, 'confirmable': True, 'metadata_status': 'ready',
                 'review_metadata_version': local_identification.REVIEW_METADATA_VERSION}
    assert not local_identification.reviewable(described, duration=180)
    assert local_identification.reviewable({**described, 'musicbrainz_duration': 181}, duration=180)


@pytest.mark.parametrize('artist', ['Trentemøller Featuring Ane Trolle', 'Trentemøller'])
@pytest.mark.parametrize('separator', [' - ', ' – ', ' — '])
def test_comparison_recognizes_song_title_after_filename_artist(artist, separator):
    file = {'title': f'Trentemøller{separator}Moan (Trentemøller Dub Remix)', 'duration': 442}
    candidate = {'title': 'Moan (Trentemøller Dub Remix)', 'artist': artist,
                 'musicbrainz_duration': 442}
    assert local_identification.candidate_comparison(candidate, file, filename=True) == []


def test_filename_artist_conflict_is_visible_for_a_review_candidate():
    file = {'title': 'Sia - Chandelier', 'artist': '', 'duration': 216}
    candidate = {'title': 'Chandelier', 'artist': 'Sam Tsui', 'musicbrainz_duration': 216}
    assert local_identification.candidate_comparison(candidate, file, filename=True) == [
        'The artist name differs from this file.']


def test_filename_artist_conflict_needs_an_explicit_review_choice(monkeypatch):
    reference = '11111111-1111-4111-8111-111111111111'
    candidate = {'recording_id': reference, 'acoustid_id': 'fingerprint', 'score': .99,
                 'confirmable': True, 'title': 'Chandelier', 'artist': 'Sam Tsui',
                 'metadata_status': 'ready',
                 'review_metadata_version': local_identification.REVIEW_METADATA_VERSION}
    evidence = {'reason': 'metadata_pending', 'candidates': [candidate]}
    file = {'title': 'Sia - Chandelier', 'artist': '', 'duration': 216, 'tagged': False}
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: {
        'id': reference, 'title': 'Chandelier', 'length': 216000,
        'artist-credit': [{'name': 'Sam Tsui'}]})

    unresolved = local_identification.resolve_evidence(evidence, file, store=object())
    assert 'identification' not in unresolved
    assert unresolved['identity_evidence']['reason'] == 'ambiguous'
    assert unresolved['identity_evidence']['candidates'][0]['confirmable']
    selected = {**evidence, 'selected': reference}
    assert 'identification' not in local_identification.resolve_evidence(selected, file, store=object())
    acknowledged = {**selected, 'artist_conflict_confirmed': reference}
    assert local_identification.resolve_evidence(acknowledged, file, store=object())[
        'identification']['recording_id'] == reference


def test_filename_artist_agreement_allows_automatic_identification(monkeypatch):
    reference = '11111111-1111-4111-8111-111111111111'
    candidate = {'recording_id': reference, 'acoustid_id': 'fingerprint', 'score': .99,
                 'confirmable': True, 'title': 'Chandelier', 'artist': 'Sia'}
    evidence = {'reason': 'metadata_pending', 'candidates': [candidate]}
    file = {'title': 'Sia - Chandelier', 'artist': '', 'duration': 216, 'tagged': False}
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: {
        'id': reference, 'title': 'Chandelier', 'length': 216000,
        'artist-credit': [{'name': 'Sia'}]})
    assert local_identification.resolve_evidence(evidence, file, store=object())[
        'identification']['recording_id'] == reference


@pytest.mark.parametrize('reverse', [False, True])
def test_filename_can_choose_a_close_match_among_distinct_mixes(reverse):
    file = {'title': 'Sia - Chandelier', 'artist': '', 'duration': 216, 'tagged': False}
    candidates = [
        {'recording_id': 'spatial-mix', 'title': 'Chandelier', 'artist': 'Sia',
         'disambiguation': '360 Reality Audio mix', 'musicbrainz_duration': 216.0,
         'score': .988, 'confirmable': True, 'metadata_status': 'ready'},
        {'recording_id': 'ordinary-mix', 'title': 'Chandelier', 'artist': 'Sia',
         'disambiguation': '', 'musicbrainz_duration': 215.28,
         'score': .988, 'confirmable': True, 'metadata_status': 'ready'},
    ]
    if reverse:
        candidates.reverse()
    selected = local_identification.filename_selection(candidates, file)
    assert selected['recording_id'] == 'spatial-mix'


@pytest.mark.parametrize('release_fields', [{'release_ids': []}, {'metadata_retry_at': 160}])
def test_exact_filename_match_can_resolve_while_unrelated_candidate_details_wait(monkeypatch, release_fields):
    exact = '926a46d9-52dc-4d0e-8693-ba894eeae3ba'
    evidence = {'reason': 'ambiguous', 'candidates': [
        {'recording_id': exact, 'acoustid_id': 'saved-fingerprint', 'score': .985,
         'confirmable': True, 'title': 'Moan (Trentemøller Dub Remix)',
         'artist': 'Trentemøller', 'musicbrainz_duration': 442,
         'metadata_status': 'ready', 'review_metadata_version': local_identification.REVIEW_METADATA_VERSION,
         **release_fields},
        {'recording_id': 'unrelated-remix', 'acoustid_id': 'saved-fingerprint', 'score': .985,
         'confirmable': True, 'title': 'Moan (Radio Slave Remix)', 'artist': 'Trentemøller',
         'metadata_status': 'ready', 'metadata_retry_at': 160},
    ]}
    row = {'title': 'Trentemøller - Moan (Trentemøller Dub Remix)',
           'artist': '', 'duration': 442, 'tagged': False}
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_kwargs: {
        'id': reference, 'title': 'Moan (Trentemøller Dub Remix)', 'length': 442000,
        'artist-credit': [{'name': 'Trentemøller'}], 'releases': [],
    })
    result = local_identification.resolve_ambiguous_evidence(evidence, row, store=object(), now=100)
    assert result['identification']['recording_id'] == exact
    assert result['identity_evidence']['candidates'][1] == evidence['candidates'][1]


@pytest.mark.parametrize('title,artist', [
    ('Moan (Trentemøller Dub Remix)', 'Trentemøller'),
    ('Moan (Trentemoller Dub Remix)', 'Trentemøller'),
    ('Moan (Trentemøller Dub Remix)', 'Trentemøller Featuring Ane Trolle'),
    ('', 'Trentemøller'),
    ('Moan (Trentemøller Dub Remix)', ''),
])
def test_filename_waits_for_an_unfinished_plausible_candidate(monkeypatch, title, artist):
    exact = {'recording_id': 'complete', 'acoustid_id': 'fingerprint', 'score': .985,
             'confirmable': True, 'title': 'Moan (Trentemøller Dub Remix)',
             'artist': 'Trentemøller', 'musicbrainz_duration': 442,
             'metadata_status': 'ready', 'review_metadata_version': local_identification.REVIEW_METADATA_VERSION,
             'release_ids': []}
    pending = {'recording_id': 'pending', 'acoustid_id': 'fingerprint', 'score': .985,
               'confirmable': True, 'title': title, 'artist': artist,
               'metadata_status': 'ready', 'metadata_retry_at': 160}
    evidence = {'reason': 'ambiguous', 'candidates': [exact, pending]}
    row = {'title': 'Trentemøller - Moan (Trentemøller Dub Remix)',
           'artist': '', 'duration': 442, 'tagged': False}
    monkeypatch.setattr(musicbrainz, 'recording_details',
                        lambda *_args, **_kwargs: pytest.fail('Pending details are not due yet'))
    result = local_identification.resolve_ambiguous_evidence(evidence, row, store=object(), now=100)
    assert 'identification' not in result
    assert result['identity_evidence']['reason'] == 'ambiguous'
    assert result['identity_evidence']['candidates'] == evidence['candidates']


def test_filename_waits_for_a_plausible_candidates_missing_duration_then_reconsiders(monkeypatch):
    ready = {'recording_id': 'complete', 'acoustid_id': 'fingerprint', 'score': .985,
             'confirmable': True, 'title': 'Moan (Trentemøller Dub Remix)', 'artist': 'Trentemøller',
             'metadata_status': 'ready', 'review_metadata_version': local_identification.REVIEW_METADATA_VERSION}
    evidence = {'reason': 'ambiguous', 'candidates': [
        {**ready, 'musicbrainz_duration': 442, 'release_ids': []},
        {**ready, 'recording_id': 'pending', 'metadata_retry_at': 160},
    ]}
    row = {'title': 'Trentemøller - Moan (Trentemøller Dub Remix)',
           'artist': '', 'duration': 442, 'tagged': False}
    requested = []

    def details(reference, **_kwargs):
        requested.append(reference)
        return {'id': reference, 'title': ready['title'], 'artist-credit': [{'name': ready['artist']}],
                'length': 480000 if reference == 'pending' else 442000, 'releases': []}

    monkeypatch.setattr(musicbrainz, 'recording_details', details)
    waiting = local_identification.resolve_ambiguous_evidence(evidence, row, store=object(), now=100)
    assert 'identification' not in waiting
    assert requested == []
    resumed = local_identification.resolve_ambiguous_evidence(
        waiting['identity_evidence'], row, store=object(), now=160)
    assert resumed['identification']['recording_id'] == 'complete'
    assert requested == ['pending', 'complete']


def test_numbered_filename_does_not_claim_the_track_number_is_an_artist():
    candidate = {'title': 'Chandelier', 'artist': 'Sia'}
    file = {'title': '07 - Chandelier [Abcdef12-_X]', 'artist': ''}
    assert not local_identification.filename_artist_conflict(candidate, file, filename=True)


@pytest.mark.parametrize('candidate_title', [
    'Moan', 'Moan (Trentemøller remix)', 'Moan (Radio Edit)', 'Another Song (Trentemøller Dub Remix)',
])
def test_filename_artist_comparison_keeps_song_and_version_differences(candidate_title):
    file = {'title': 'Trentemøller - Moan (Trentemøller Dub Remix)', 'duration': 442}
    candidate = {'title': candidate_title, 'artist': 'Trentemøller', 'musicbrainz_duration': 442}
    assert local_identification.candidate_comparison(candidate, file, filename=True) == [
        'The title differs from this file.']


def test_comparison_does_not_remove_part_of_a_tagged_song_title():
    file = {'title': 'Moan - Dub Remix', 'artist': 'Trentemøller', 'duration': 442}
    candidate = {'title': 'Dub Remix', 'artist': 'Trentemøller', 'musicbrainz_duration': 442}
    assert local_identification.candidate_comparison(candidate, file) == ['The title differs from this file.']
    assert local_identification.candidate_comparison({**candidate, 'title': file['title']}, file,
                                                    filename=True) == []


def test_candidate_artwork_requires_a_separately_confirmed_catalog_identity(store):
    reference = '11111111-1111-4111-8111-111111111111'
    entry = store.tracks.upsert_track('candidate-video', 'Song', 'Artist', '', 180, 1,
                                     thumbnail='https://example.org/cover.jpg')
    recording = store.tracks.catalog_subject(entry)['recording_id']
    assert store.tracks.recording_review_metadata([reference]) == {}
    store.tracks.edit_recording_relationships('candidate-video', 'confirm_musicbrainz_recording',
        now=2, reference=reference, candidate=None, expected_recording=recording)
    assert store.tracks.recording_review_metadata([reference])[reference]['thumbnail'] == 'https://example.org/cover.jpg'
    assert store.tracks.recording_review_metadata(['22222222-2222-4222-8222-222222222222']) == {}


@pytest.mark.parametrize('other_title,tagged,expected', [
    ('Narrow (Ataman live remix)', False, True),
    ('Hire the Birds (DJ Balduin’s Powerdive mix)', False, False),
    ('Narrow (Ataman live remix)', True, False),
])
def test_filename_only_breaks_a_strong_musicbrainz_fingerprint_tie(monkeypatch, other_title, tagged, expected):
    right, other = '11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222'
    right_title = 'Hire the Birds (DJ Balduin’s Powerdive mix)'
    evidence = {'reason': 'ambiguous', 'candidates': [
        {'recording_id': other, 'acoustid_id': 'other', 'score': .98, 'confirmable': True},
        {'recording_id': right, 'acoustid_id': 'right', 'score': .99, 'confirmable': True},
    ]}
    row = {'title': 'Hire The Birds (Dj Balduin Powerdive Mix)', 'file': 'Hire The Birds.mp3',
           'artist': '', 'duration': 405, 'tagged': tagged}

    def details(reference, **_kwargs):
        return {'id': reference, 'title': other_title if reference == other else right_title,
                'length': 405000, 'artist-credit': [{'name': 'Tibi Dabo'}]}

    monkeypatch.setattr(musicbrainz, 'recording_details', details)
    result = local_identification.resolve_ambiguous_evidence(evidence, row, store=object())
    assert ('identification' in result) is expected
    if expected:
        assert result['identification']['recording_id'] == right
        assert result['identification']['matcher'] == local_identification.FILENAME_MATCHER_VERSION
    else:
        assert result['identity_evidence']['reason'] == 'ambiguous'


def test_filename_tie_break_keeps_a_lower_scored_near_name_ambiguous(monkeypatch):
    right, alternate = '11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222'
    evidence = {'reason': 'ambiguous', 'candidates': [
        {'recording_id': right, 'score': .98, 'acoustid_id': 'right', 'confirmable': True},
        {'recording_id': alternate, 'score': .92, 'acoustid_id': 'alternate', 'confirmable': True},
    ]}
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_kwargs: {
        'id': reference, 'title': 'Hire the Birds (DJ Balduin Powerdive mix)',
        'length': 405000, 'artist-credit': [{'name': 'Tibi Dabo'}],
    })
    result = local_identification.resolve_ambiguous_evidence(
        evidence, {'title': 'Hire the Birds (DJ Balduin Powerdive mix)', 'duration': 405, 'tagged': False},
        store=object())
    assert result['identity_evidence']['reason'] == 'ambiguous'
    assert 'identification' not in result


def test_saved_ambiguous_evidence_is_rechecked_once_for_filename_matcher(monkeypatch):
    evidence = {'reason': 'ambiguous', 'filename_matcher': 'acoustid-filename-musicbrainz-v3', 'candidates': [{
        'recording_id': 'candidate', 'confirmable': True, 'metadata_status': 'ready',
        'review_metadata_version': local_identification.REVIEW_METADATA_VERSION, 'release_ids': [],
    }]}
    row = {'root': '/music', 'duration': 200, 'identity_evidence': evidence}
    worker = object.__new__(local_music.LocalMusic)
    worker.lock = local_music.DomainLock('local music state', reentrant=True)
    worker._catalog_reviews = {}
    worker.store = SimpleNamespace(settings={})
    worker._published = ({'files': {'file': row}, 'folders': {'/music': {}}, 'identity_retry': {}}, {})
    # This is the pending-evidence policy check; catalog synchronization is
    # exercised with real stores in the metadata-copy tests.
    monkeypatch.setattr(local_music.LocalMusic, 'catalog', property(lambda self: self._published[1]))
    monkeypatch.setattr(local_music, 'source_available', lambda *_args: True)
    monkeypatch.setattr(local_music, 'verified_identification', lambda *_args: None)
    monkeypatch.setattr(local_music.acoustid, 'configured', lambda *_args: True)
    assert [(identity, deadline) for identity, _, deadline in worker._pending_identification()] == [('file', 0)]
    row['identity_evidence'] = {**evidence, 'filename_matcher': local_identification.FILENAME_MATCHER_VERSION,
                               'matching_version': local_identification.MATCHING_VERSION,
                               'filename_formats': list(local_filename_formats.DEFAULTS)}
    assert list(worker._pending_identification()) == []
    worker.store.settings[local_filename_formats.SETTING] = '[]'
    assert len(list(worker._pending_identification())) == 1


def test_candidate_cover_comes_from_its_musicbrainz_releases_without_identifying_file(monkeypatch, store):
    from yt_playlist.providers import coverart

    release = '11111111-1111-4111-8111-111111111111'
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: {
        'id': 'candidate', 'title': 'Song', 'artist-credit': [{'name': 'Artist'}],
        'releases': [{'id': release, 'title': 'Album'}]})
    requested = []
    def front_cover(releases):
        requested.append(releases)
        return 'https://example.org/album.jpg'
    monkeypatch.setattr(coverart, 'front_cover', front_cover)
    result = local_identification.describe_candidates({'reason': 'ambiguous', 'candidates': [
        {'recording_id': 'candidate', 'confirmable': True}]}, store=store)
    assert 'identification' not in result
    assert result['identity_evidence']['candidates'][0]['thumbnail'] == 'https://example.org/album.jpg'
    assert requested == [[release]]


def test_candidate_cover_fetch_retries_after_transient_unavailable_result(store, monkeypatch):
    from yt_playlist.providers import coverart

    release = '11111111-1111-4111-8111-111111111111'
    details = []
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: details.append(1) or {
        'id': 'candidate', 'title': 'Song', 'artist-credit': [{'name': 'Artist'}],
        'releases': [{'id': release, 'title': 'Album'}]})
    calls = []

    def cover(_releases):
        calls.append(_releases)
        if len(calls) == 1:
            # The real wrapper reports a transport failure through probe_errors;
            # a bare None without that failure instead means a confirmed miss.
            raise TimeoutError('Cover archive temporarily unavailable')
        return 'https://example.org/album.jpg'

    monkeypatch.setattr(coverart, 'front_cover', cover)
    first = local_identification.describe_candidates({'reason': 'ambiguous', 'candidates': [
        {'recording_id': 'candidate', 'confirmable': True}]}, store=store, now=100)['identity_evidence']
    assert not first['candidates'][0].get('thumbnail')
    assert local_identification.review_metadata_pending(first)
    assert local_identification.reviewable(first['candidates'][0], first)
    retry_at = local_identification.review_metadata_retry_at(first)
    assert retry_at > 100
    assert local_identification.describe_candidates(first, store=store, now=retry_at - 1)['identity_evidence'] == first
    assert len(calls) == 1
    second = local_identification.describe_candidates(first, store=store, now=retry_at)['identity_evidence']
    assert second['candidates'][0]['thumbnail'] == 'https://example.org/album.jpg'
    assert not local_identification.review_metadata_pending(second)
    assert len(calls) == 2 and len(details) == 1


def test_confirmed_candidate_cover_miss_completes_without_retry(store, monkeypatch):
    from yt_playlist.providers import coverart

    release = '11111111-1111-4111-8111-111111111111'
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: {
        'id': 'candidate', 'title': 'Song', 'artist-credit': [{'name': 'Artist'}],
        'releases': [{'id': release, 'title': 'Album'}]})
    calls = []
    monkeypatch.setattr(coverart, 'front_cover', lambda releases: calls.append(releases))
    first = local_identification.describe_candidates({'reason': 'ambiguous', 'candidates': [
        {'recording_id': 'candidate', 'confirmable': True}]}, store=store, now=100)['identity_evidence']
    assert first['candidates'][0]['artwork_status'] == 'absent'
    assert not local_identification.review_metadata_pending(first)
    assert local_identification.describe_candidates(first, store=store, now=1000)['identity_evidence'] == first
    assert calls == [[release]]


def test_saved_candidate_without_cover_result_retries_without_refetching_metadata(store, monkeypatch):
    from yt_playlist.providers import coverart

    candidate = {'recording_id': 'candidate', 'confirmable': True, 'title': 'Song', 'artist': 'Artist',
                 'metadata_status': 'ready', 'review_metadata_version': local_identification.REVIEW_METADATA_VERSION,
                 'release_ids': ['11111111-1111-4111-8111-111111111111'], 'thumbnail': None}
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_args, **_kwargs: pytest.fail('Metadata is saved'))
    monkeypatch.setattr(coverart, 'front_cover', lambda releases: 'https://example.org/album.jpg')
    evidence = {'reason': 'ambiguous', 'candidates': [candidate]}
    assert local_identification.review_metadata_pending(evidence)
    refreshed = local_identification.describe_candidates(evidence, store=store)['identity_evidence']
    assert refreshed['candidates'][0]['thumbnail'] == 'https://example.org/album.jpg'


def test_later_candidate_outage_keeps_earlier_release_details(store, monkeypatch):
    """A transient provider error must not erase earlier completed candidate work."""
    from yt_playlist.integrations.base import IntegrationUnavailable
    from yt_playlist.providers import coverart

    first, second = '11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222'
    release = '33333333-3333-4333-8333-333333333333'
    evidence = {'reason': 'ambiguous', 'candidates': [
        {'recording_id': first, 'confirmable': True, 'title': 'Song', 'artist': 'Artist',
         'score': .99, 'metadata_status': 'ready',
         'review_metadata_version': local_identification.REVIEW_METADATA_VERSION},
        {'recording_id': second, 'confirmable': True, 'title': 'Song', 'artist': 'Artist',
         'score': .98, 'metadata_status': 'ready',
         'review_metadata_version': local_identification.REVIEW_METADATA_VERSION},
    ]}
    calls = []
    unavailable = [True]

    def details(reference, **_kwargs):
        calls.append(reference)
        if reference == second and unavailable[0]:
            raise IntegrationUnavailable('musicbrainz', 'HTTP 503', 160)
        return {'id': reference, 'title': 'Song', 'length': 180000,
                'artist-credit': [{'name': 'Artist'}],
                'releases': [{'id': release, 'title': 'Album'}]}

    monkeypatch.setattr(musicbrainz, 'recording_details', details)
    monkeypatch.setattr(coverart, 'front_cover', lambda _releases: None)
    described = local_identification.describe_candidates(evidence, store=store, now=100)['identity_evidence']
    assert described['candidates'][0]['release_ids'] == [release]
    assert described['candidates'][1].get('release_ids') is None
    assert local_identification.review_metadata_retry_at(described) == 160
    assert 'identification' not in local_identification.resolve_ambiguous_evidence(
        described, {'title': 'Song', 'artist': 'Artist', 'duration': 180, 'tagged': False},
        store=store, now=100)
    assert calls == [first, second]
    assert local_identification.describe_candidates(described, store=store, now=159)['identity_evidence'] == described
    assert calls == [first, second]
    unavailable[0] = False
    completed = local_identification.describe_candidates(described, store=store, now=160)['identity_evidence']
    assert completed['candidates'][1]['release_ids'] == [release]
    assert 'metadata_retry_at' not in completed['candidates'][1]
    assert calls == [first, second, second]
