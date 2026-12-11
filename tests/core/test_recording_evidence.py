"""Evidence planning is pure and never removes real recording distinctions."""
import pytest

from yt_playlist.core.recording_evidence import (
    RecordingProof, assess_recording, required_evidence, release_matches,
)


def row(title='Song', artist='Artist', **values):
    return dict(title=title, artist=artist, duration_s=180, **values)


def test_all_conflicts_are_reported_before_planning_alias_work():
    source = row('Song (Named Remix)', 'Alias')
    candidate = row('Song (Other Remix)', 'Canonical')
    assessment = assess_recording(source, candidate)
    assert assessment.conflicts == ('different_title_or_version', 'different_performers')
    assert required_evidence([assessment]) == ()
    candidate['duration_s'] = 300
    assert 'different_duration' in assess_recording(source, candidate).conflicts
    assert required_evidence([assess_recording(source, candidate)]) == ()


def test_missing_duration_does_not_authorize_a_name_only_provider_investigation():
    candidate = row(artist='Canonical')
    candidate.pop('duration_s')
    assert not required_evidence([assess_recording(row(artist='Alias'), candidate)])


def test_equivalent_questions_are_deduplicated_by_subject_not_occurrence():
    candidate = row(artist='Canonical')
    assessments = [assess_recording(row(artist='Alias'), candidate) for _ in range(30)]
    requests = required_evidence(assessments)
    assert len(requests) == 1 and requests[0].aliases


def proof(*, title='Song', aliases=('Alias',), labels=(), genres=()):
    return RecordingProof(recordings=({'id': 'recording', 'title': title, 'duration_s': 180,
        'artists': [{'id': 'artist', 'name': 'Canonical', 'canonical_name': 'Canonical'}],
        'releases': [{'id': 'release', 'title': 'Album'}], 'genres': genres},),
        artists={'artist': {'id': 'artist', 'name': 'Canonical', 'aliases': aliases}},
        releases={'release': {'id': 'release', 'labels': labels, 'genres': genres}})


def test_scoped_alias_evidence_does_not_change_the_input_or_known_names():
    names = {}
    candidate = row(artist='Canonical', album='Album')
    assessment = assess_recording(row(artist='Alias'), candidate, proof=proof(), aliases=names)
    assert assessment.reason == 'matched'
    assert candidate['artist'] == 'Canonical' and names == {}
    assert assess_recording(row(artist='Alias'), row(artist='Other'), proof=proof()).reason != 'matched'
    assert assess_recording(row(artist='Alias'), {**candidate, 'duration_s': 300}, proof=proof()).reason != 'matched'


@pytest.mark.parametrize('annotation,accepted', [
    ('[Label] [Melodic House & Techno]', True),
    ('[Unknown Label]', False), ('[Other Remix]', False),
    ('[Live]', False), ('[Slowed Down]', False), ('[Part 2]', False),
])
def test_only_provider_corroborated_upload_annotations_can_be_omitted(annotation, accepted):
    source = row('Song (Named Remix)', 'Canonical')
    candidate = row('Song (Named Remix) ' + annotation, 'Canonical',
                    metadata_basis='video_title', provider_title='Canonical - raw upload title')
    facts = proof(title='Song (Named Remix)', labels=('Label',), genres=('Melodic House', 'Techno'))
    assessment = assess_recording(source, candidate, proof=facts)
    assert (assessment.reason == 'matched') == accepted
    assert candidate['title'].endswith(annotation)
    assert assessment.description['provider_title'] == candidate['provider_title']


def test_official_recording_qualifiers_are_not_upload_annotations():
    source = row(artist='Canonical')
    candidate = row('Song [Label]', 'Canonical')
    assert assess_recording(source, candidate, proof=proof(labels=('Label',))).reason != 'matched'


def test_release_identity_requires_the_complete_ordered_recording_sequence():
    tracks = [row('One'), row('Two'), row('One')]
    assert release_matches(tracks, [dict(track) for track in tracks])
    assert not release_matches(tracks, [tracks[0], tracks[0], tracks[1]])
    assert not release_matches(tracks, tracks[:2])
    assert not release_matches(tracks, [tracks[0], {**tracks[1], 'title': 'Two (Live)'}, tracks[2]])
    assert not release_matches(tracks, [tracks[0], {**tracks[1], 'versions': ('Live',)}, tracks[2]])
    assert not release_matches(tracks, [{**track, 'duration_s': None} for track in tracks])
