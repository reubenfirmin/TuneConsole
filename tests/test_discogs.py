"""Discogs search hits must describe the requested artist and release before supplying metadata."""
from contextlib import nullcontext

import pytest

from yt_playlist.providers import discogs, waterfall

pytestmark = pytest.mark.usefixtures('canonical_genre_matcher')


def test_unrelated_search_hit_cannot_supply_earliest_year(monkeypatch):
    # An unrelated Schumann recording cannot supply the earliest release year.
    monkeypatch.setattr(discogs, "_search", lambda query, tok: [
        {"title": "Critical Choice - For Those Who Dance", "year": "2026",
         "genre": ["Electronic"], "style": ["Psy-Trance", "Progressive Trance"]},
        {"title": "Terre Thaemlitz - Snowflakes & Dog Whistles", "year": "2024",
         "genre": ["Electronic"], "style": ["Ambient"]},
        {"title": "Infernal Legions Of Mordor - Discography Boxed Set", "year": "2024",
         "genre": ["Rock"], "style": ["Noisecore"]},
        {"title": "Schumann* - Alexander Brailowsky - Carnaval, Op. 9 / Fantasia In C, Op. 17",
         "year": "1952", "genre": ["Classical"], "style": ["Romantic"]},
    ])
    assert discogs.enrich("For Those Who Dance", "Critical Choice") == "2026"


@pytest.mark.parametrize("other_title", ["Other Artist - For Those Who Dance",
                                       "Critical Choice - Different Release"])
def test_wrong_artist_or_title_cannot_supply_release_year(monkeypatch, other_title):
    monkeypatch.setattr(discogs, "_search", lambda query, tok: [
        {"title": other_title, "year": "1952", "genre": ["Classical"]},
        {"title": "Critical Choice - For Those Who Dance", "year": "2026",
         "style": ["Psy-Trance"]},
    ])
    assert discogs.enrich("For Those Who Dance", "Critical Choice") == "2026"


def test_matching_reissues_keep_earliest_year_and_normalize_artist_suffix(monkeypatch):
    monkeypatch.setattr(discogs, "_search", lambda query, tok: [
        {"title": "Björk (2) - Hyperballad (Remastered)", "year": "2015", "genre": ["Electronic"]},
        {"title": "Bjork - Hyperballad", "year": "1995", "genre": ["Electronic"]},
        {"title": "Bjork - A Different Song", "year": "1977", "genre": ["Pop"]},
    ])
    assert discogs.enrich("Hyperballad", "Björk") == "1995"


def test_unmatched_search_results_are_a_miss(monkeypatch):
    monkeypatch.setattr(discogs, "_search", lambda query, tok: [
        {"title": "Schumann - Carnaval", "year": "1952", "genre": ["Classical"]},
        {"year": "1900", "genre": ["Rock"]},
    ])
    assert discogs.enrich("For Those Who Dance", "Critical Choice") is None


def test_matching_release_without_year_does_not_borrow_one(monkeypatch):
    monkeypatch.setattr(discogs, "_search", lambda query, tok: [
        {"title": "Critical Choice - For Those Who Dance", "style": ["Psy-Trance"]},
        {"title": "Schumann - Carnaval", "year": "1952", "genre": ["Classical"]},
    ])
    assert discogs.enrich("For Those Who Dance", "Critical Choice") is None


def test_deco_unrelated_results_are_not_metadata_options(monkeypatch):
    monkeypatch.setattr(discogs, "_search", lambda query, tok: [
        {"id": 1, "title": "IAMX - Dogmatic Infidel Comedown OK", "year": "2010"},
        {"id": 2, "title": "Lana Del Rey - Honeymoon", "year": "2015"},
        {"id": 3, "title": "David Crowder*Band - Sunsets & Sushi", "year": "2005",
         "genre": ["Rock"], "style": ["Alternative Rock"]},
    ])
    def unexpected_lookup(*args, **kwargs):
        raise AssertionError("Unrelated artists do not need release lookups")
    monkeypatch.setattr(discogs, "_get", unexpected_lookup)
    assert discogs.enrich("You & Me", "Deco (BE)") is None


@pytest.mark.parametrize("compilation", [False, True])
def test_album_hit_must_contain_the_requested_artists_track(monkeypatch, compilation):
    monkeypatch.setattr(discogs, "_search", lambda query, tok: [
        {"id": 1, "title": "Björk - Unrelated Album", "year": "1980", "genre": ["Pop"]},
        {"id": 2, "title": ("Various" if compilation else "Björk") + " - Post",
         "year": "1995", "genre": ["Electronic"]},
    ])
    def fake_get(path, params, tok, **kwargs):
        if path == "releases/1":
            return {"artists": [{"name": "Björk"}], "tracklist": [{"title": "Another Song"}]}
        assert path == "releases/2"
        return {"artists": [{"name": "Various" if compilation else "Björk"}], "tracklist": [
            {"title": "Hyperballad", **({"artists": [{"name": "Björk"}]} if compilation else {})}]}
    monkeypatch.setattr(discogs, "_get", fake_get)
    assert discogs.enrich("Hyperballad", "Björk") == "1995"


def test_release_lookup_failure_does_not_validate_album(monkeypatch):
    monkeypatch.setattr(discogs, "_search", lambda query, tok: [
        {"id": 1, "title": "Björk - Post", "year": "1995", "genre": ["Electronic"]}])
    def fail(*args, **kwargs):
        raise OSError("timeout")
    monkeypatch.setattr(discogs, "_get", fail)
    assert discogs.enrich("Hyperballad", "Björk") is None


@pytest.mark.parametrize('release_title,basis,formats,expected_genre_basis,expected_genre', [
    ('Artist - Song', 'exact_release_title', ['Single'], True, 'Trip Hop'),
    ('Artist - Album', 'verified_tracklist', ['Album'], False, 'Trip Hop'),
    ('Artist - Song', 'exact_release_title', ['Album'], False, 'Trip Hop'),
    ('Various - Compilation', 'verified_tracklist', ['Compilation'], False, None),
])
def test_release_tags_keep_scope_identity_and_match_provenance(
        store, monkeypatch, release_title, basis, formats, expected_genre_basis, expected_genre):
    monkeypatch.setattr(discogs, 'token', lambda store=None: 'test-token')
    monkeypatch.setattr(discogs, 'access', lambda store=None: nullcontext())
    monkeypatch.setattr(discogs, 'tripped', lambda: False)
    monkeypatch.setattr(discogs, '_search', lambda query, tok: [
        {'id': 321, 'title': release_title, 'format': formats,
         'genre': ['Electronic'], 'style': ['Trip Hop']}])
    is_comp = 'Compilation' in formats
    monkeypatch.setattr(discogs, 'release_details', lambda *args, **kwargs: {
        'artists': [{'name': 'Various' if is_comp else 'Artist'}],
        'formats': [{'name': 'File', 'descriptions': formats}],
        'tracklist': [{'title': 'Song', **({'artists': [{'name': 'Artist'}]} if is_comp else {})}]})
    entry = store.tracks.upsert_track('discogs-song', 'Song', 'Artist', None, 200,
                                      thumbnail='https://example.test/art')

    done = waterfall.run_waterfall(store, [store.tracks.track_for_waterfall(entry)],
        [{'name': 'discogs', 'enabled': True}], lambda event: None,
        registry={'discogs': discogs}, run_id='discogs-provenance')

    assert done == [entry]
    assert (store.tracks.get_track_enrichment(entry)[0] or None) == expected_genre
    observed = [row for row in store.enrichment_state.metadata_observations('song|artist')
                if row['provider'] == 'discogs']
    assert len(observed) == 1
    assert observed[0]['value'] == [
        {'kind': 'style', 'name': 'Trip Hop'}, {'kind': 'genre', 'name': 'Electronic'}]
    provenance = observed[0]['provenance']
    assert provenance['scope'] == 'release' and provenance['entity_id'] == '321'
    assert provenance['delivery_id'] == 'discogs-provenance'
    assert provenance['source_path'] == 'database/search:style+genre'
    assert provenance['match_evidence']['release_id'] == 321
    assert provenance['match_evidence']['basis'] == basis
    assert bool(provenance['match_evidence']['genre_basis']) == expected_genre_basis
    assert provenance['match_evidence']['compilation'] == is_comp


@pytest.mark.parametrize('formats,track_titles,expected', [
    (['Single'], ['Song', 'Song (Club Remix)'], ('Trip Hop', 'Electronic')),
    ([], ['Song'], ('Trip Hop', 'Electronic')),
    ([], ['Song', 'Other'], ()),
    (['Album'], ['Song'], ()),
    (['Single', 'Compilation'], ['Song', 'Other'], ()),
    (['EP'], ['Song', 'Other'], ()),
    (['LP'], ['Song'], ()),
    (['Single'], ['Song (Club Remix)'], ()),
    (['Single'], [], ()),
])
def test_only_verified_song_or_single_genres_are_offered(monkeypatch, formats, track_titles, expected):
    monkeypatch.setattr(discogs, '_search', lambda *args: [
        {'id': 321, 'title': 'Artist - Song', 'year': 1995,
         'genre': ['Electronic'], 'style': ['Trip Hop']}])
    reads = []

    def details(identity, **kwargs):
        reads.append(identity)
        return {'artists': [{'name': 'Artist'}],
                'formats': [{'name': 'File', 'descriptions': formats}],
                'tracklist': [{'title': value} for value in track_titles]}

    monkeypatch.setattr(discogs, 'release_details', details)
    result = discogs.probe({'title': 'Song', 'artist': 'Artist'}, tok='test-token')
    assert result.genre_tags == expected
    assert result.fields['year'] == '1995'
    assert reads == [321]  # Credits and genre verification share the detail request.


@pytest.mark.parametrize('title,release_artist,track_artist', [
    ('Song (Club Remix)', 'Artist', 'Artist'),
    ('B Side', 'Artist', 'Artist'),
    ('Song', 'Other Artist', 'Other Artist'),
    ('Song', 'Artist', 'Other Artist'),
])
def test_single_cannot_supply_genres_to_another_version_b_side_or_artist(
        monkeypatch, title, release_artist, track_artist):
    monkeypatch.setattr(discogs, '_search', lambda *args: [
        {'id': 321, 'title': f'{release_artist} - Song', 'format': ['Single'], 'style': ['Ambient']}])
    monkeypatch.setattr(discogs, 'release_details', lambda *args, **kwargs: {
        'artists': [{'name': release_artist}], 'tracklist': [
            {'title': 'Song', 'artists': [{'name': track_artist}]},
            {'title': 'Song (Club Remix)'}, {'title': 'B Side'}]})
    result = discogs.probe({'title': title, 'artist': 'Artist'}, tok='test-token')
    assert result.genre_tags == ()


def test_detail_tags_and_nested_track_identity_supply_the_single_genre(monkeypatch):
    monkeypatch.setattr(discogs, '_search', lambda *args: [
        {'id': 321, 'title': 'Artist - Song', 'format': ['Single'], 'style': ['Rock']}])
    monkeypatch.setattr(discogs, 'release_details', lambda *args, **kwargs: {
        'artists': [{'name': 'Artist'}], 'styles': ['Ambient'], 'genres': ['Electronic'],
        'tracklist': [{'type_': 'heading', 'title': 'Disc one'},
                      {'type_': 'index', 'title': 'Song', 'sub_tracks': [
                          {'title': 'Song'}, {'title': 'Song (Dub)'}]}]})
    result = discogs.probe({'title': 'Song', 'artist': 'Artist'}, tok='test-token')
    assert result.genre_tags == ('Ambient', 'Electronic')
    assert result.observations[0].source_path == 'releases:styles+genres'


def test_failed_detail_lookup_does_not_make_single_genre_evidence(monkeypatch):
    monkeypatch.setattr(discogs, '_search', lambda *args: [
        {'id': 321, 'title': 'Artist - Song', 'year': 1995, 'format': ['Single'], 'style': ['Rock']}])

    def fail(*args, **kwargs):
        raise TimeoutError('temporary failure')

    monkeypatch.setattr(discogs, 'release_details', fail)
    result = discogs.probe({'title': 'Song', 'artist': 'Artist'}, tok='test-token')
    assert result.genre_tags == ()
    assert result.fields['year'] == '1995'


def test_index_heading_is_not_a_matching_recording(monkeypatch):
    monkeypatch.setattr(discogs, '_search', lambda *args: [
        {'id': 321, 'title': 'Artist - Song', 'format': ['Single'], 'style': ['Ambient']}])
    monkeypatch.setattr(discogs, 'release_details', lambda *args, **kwargs: {
        'artists': [{'name': 'Artist'}], 'tracklist': [
            {'type_': 'index', 'title': 'Song', 'sub_tracks': [
                {'title': 'Part One'}, {'title': 'Part Two'}]}]})
    assert discogs.probe({'title': 'Song', 'artist': 'Artist'}, tok='test-token').genre_tags == ()
