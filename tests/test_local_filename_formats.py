"""Filename hypotheses must agree with fingerprint candidates, never replace tags."""
import json
from types import SimpleNamespace

import pytest

from yt_playlist.library import local_filename_formats as formats, local_identification as identification
from yt_playlist.providers import musicbrainz
from yt_playlist.util.recording_names import full_title


@pytest.mark.parametrize('filename,artist,title', [
    ('Trentemøller - Moan (Trentemøller Dub Remix).mp3', 'Trentemøller', 'Moan (Trentemøller Dub Remix)'),
    ('01 Trentemøller - Moan.flac', 'Trentemøller', 'Moan'),
    ('01 - Trentemøller - Moan.ogg', 'Trentemøller', 'Moan'),
    ('01 Chandelier.m4a', '', 'Chandelier'),
    ('07 - Chandelier [Abcdef12-_X].mp3', '', 'Chandelier'),
    ('1-01 Chandelier.aac', '', 'Chandelier'),
    ('Sia — Chandelier.wav', 'Sia', 'Chandelier'),
    ('Moan.mp3', '', 'Moan'),
])
def test_standard_formats_keep_complete_names(filename, artist, title):
    assert any(option['artist'] == artist and full_title(option) == title
               for option in formats.parse(filename, formats.DEFAULTS))


@pytest.mark.parametrize('filename,title,version', [
    ('U2 - One (Songs Of Surrender).mp3', 'One', 'Songs Of Surrender'),
    ('Audiofly - Atacama (Mixed).mp3', 'Atacama', 'Mixed'),
    ('Audiofly - Atacama [Unmixed].mp3', 'Atacama', 'Unmixed'),
    ('Trentemøller - Moan - Dub Remix.mp3', 'Moan', 'Dub Remix'),
])
def test_version_formats_capture_qualifier_without_a_title_only_escape(filename, title, version):
    options = [option for option in formats.parse(filename, formats.DEFAULTS) if option['artist']]
    assert options
    assert all(option['title'] == title and option['version'] == version for option in options)


def test_custom_version_format_and_missing_version_are_distinct():
    pattern = '{track}. {artist} :: {title} / {version}'
    with pytest.raises(ValueError):  # Folders are still forbidden.
        formats.compile_format(pattern)
    pattern = '{track}. {artist} :: {title} -- {version}'
    assert formats.parse('02. Audiofly :: Atacama -- Unmixed.mp3', [pattern]) == [{
        'artist': 'Audiofly', 'title': 'Atacama', 'version': 'Unmixed', 'pattern': pattern}]
    assert 'version' not in formats.parse('Audiofly - Atacama.mp3', ['{artist} - {title}'])[0]


def test_captured_version_matches_musicbrainz_disambiguation_and_rejects_other_versions():
    row = {'title': 'U2 - One (Songs Of Surrender)', 'duration': 216}
    candidate = {'title': 'One', 'artist': 'U2', 'musicbrainz_duration': 216,
                 'disambiguation': 'Songs of Surrender version'}
    assert identification.filename_candidate_rank(candidate, row) is not None
    for description in ('', 'live version', 'Apollo 440 Ambient Mix'):
        assert identification.filename_candidate_rank({**candidate, 'disambiguation': description}, row) is None


def test_custom_formats_are_literal_and_enabled_individually():
    rows = formats.validate([{'pattern': '{track}. {artist} :: {title}', 'enabled': True},
                             {'pattern': '{artist} - {title}', 'enabled': False}])
    assert formats.parse('02. Sia :: Chandelier.mp3', formats.enabled(rows)) == [
        {'artist': 'Sia', 'title': 'Chandelier', 'pattern': '{track}. {artist} :: {title}'}]
    assert formats.parse('Sia - Chandelier.mp3', formats.enabled(rows)) == []
    assert formats.load({formats.SETTING: json.dumps(rows)}) == rows
    assert formats.load({formats.SETTING: 'null'}) == formats.load(None)


@pytest.mark.parametrize('pattern', [
    '{artist}', '{artist}{title}', '{title} {title}', '{title!r}', '{title:20}', '{unknown} {title}',
    '../{title}', '{artist}/{title}', '[{title',
])
def test_invalid_or_ambiguous_format_syntax_is_rejected(pattern):
    with pytest.raises(ValueError):
        formats.validate([{'pattern': pattern, 'enabled': True}])


@pytest.mark.parametrize('row', [
    {'tagged': True}, {'artist': 'Actual artist'},
    {'original_tags': {'stream': {'TITLE': 'Actual title'}}},
    {'original_tags': {'container': {'ARTIST': 'Actual artist'}}},
])
def test_either_embedded_name_prevents_filename_parsing(row):
    assert formats.options({'title': 'Wrong artist - Wrong song', **row}) == []


@pytest.mark.parametrize('exact_present,expected', [(True, 'exact'), (False, 'alternate')])
def test_moan_exact_mix_wins_then_nordic_spelling_fallback(monkeypatch, exact_present, expected):
    titles = {'exact': 'Moan (Trentemøller Dub Remix)', 'alternate': 'Moan (Trentemoller Dub Remix)',
              'collaboration': 'Moan (Trentemøller Dub Remix)',
              'wrong': 'Moan (Trentemøller remix)'}
    if not exact_present:
        titles.pop('exact')
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': titles[reference], 'length': 442000,
        'artist-credit': [{'name': 'Trentemøller Featuring Ane Trolle' if reference == 'collaboration' else 'Trentemøller'}]})
    evidence = {'reason': 'ambiguous', 'candidates': [
        {'recording_id': reference, 'confirmable': True, 'score': .99, 'acoustid_id': reference}
        for reference in reversed(titles)]}
    result = identification.resolve_ambiguous_evidence(evidence, {
        'title': 'Trentemøller - Moan (Trentemøller Dub Remix)', 'duration': 442,
    }, store=SimpleNamespace(settings={}))
    assert result['identification']['recording_id'] == expected


def test_sia_filename_disambiguates_other_artists_and_wrong_versions(monkeypatch):
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Chandelier' if reference != 'remix' else 'Chandelier (Remix)',
        'artist-credit': [{'name': 'Sia' if reference != 'cover' else 'Sam Tsui'}],
        'length': 215280 if reference == 'studio' else 216000,
        'disambiguation': '360 Reality Audio mix' if reference == 'sia' else '',
    })
    evidence = {'reason': 'ambiguous', 'candidates': [
        {'recording_id': reference, 'confirmable': True, 'score': .99, 'acoustid_id': reference}
        for reference in ('cover', 'remix', 'studio', 'sia')]}
    result = identification.resolve_ambiguous_evidence(evidence, {
        'title': 'Sia - Chandelier', 'duration': 216,
    }, store=SimpleNamespace(settings={}))
    assert result['identification']['recording_id'] == 'sia'


def test_disabling_formats_prevents_filename_tie_break(monkeypatch):
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Chandelier', 'artist-credit': [{'name': 'Sia'}], 'length': 216000})
    store = SimpleNamespace(settings={formats.SETTING: '[]'})
    evidence = {'reason': 'ambiguous', 'candidates': [
        {'recording_id': 'sia', 'confirmable': True, 'score': .99, 'acoustid_id': 'a'}]}
    result = identification.resolve_ambiguous_evidence(evidence, {
        'title': 'Sia - Chandelier', 'duration': 216,
    }, store=store)
    assert 'identification' not in result


def test_artist_only_tag_checks_artist_without_using_filename_as_title(monkeypatch):
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda reference, **_: {
        'id': reference, 'title': 'Chandelier', 'artist-credit': [{'name': 'Sia'}], 'length': 216000})
    match, reason = identification._verified_recording('sia', {
        'title': 'Wrong artist - Wrong title', 'artist': 'Sia', 'duration': 216, 'tagged': True,
        'original_tags': {'container': {'ARTIST': 'Sia'}},
    }, store=SimpleNamespace(settings={}))
    assert reason is None and match['title'] == 'Chandelier'
