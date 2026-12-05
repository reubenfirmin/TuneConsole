"""Track tag ranking, catalog mapping, and provider agreement stay separate."""

from yt_playlist.controllers import enrichment_genres
from yt_playlist.core.enrichment_selection_policy import selected_genre
from yt_playlist.providers import genres
from yt_playlist.providers.base import EnrichmentResult


def test_ranked_track_tags_ignore_unknowns_and_keep_provider_order():
    matcher = genres.GenreMatcher.from_values({
        'electronic': 'Electronic', 'trip hop': 'Trip Hop', 'electronica': 'Electronica'})
    assert enrichment_genres.ranked_labels(
        ('seen live', 'Trip Hop', 'electronic', 'Trip Hop'), matcher) == ['Trip Hop', 'Electronic']


def test_broad_agreement_beats_a_minor_style_and_keeps_raw_evidence():
    matcher = genres.GenreMatcher.from_values({
        'electronic': 'Electronic', 'trip hop': 'Trip Hop', 'electronica': 'Electronica'})
    first = EnrichmentResult('musicbrainz', {'genre': 'Trip Hop'}, genre_tags=('Trip Hop', 'Electronic'))
    second = EnrichmentResult('itunes', genre_tags=('Electronica',))
    order = ('musicbrainz', 'itunes')
    assert enrichment_genres.provider_choice(second, [first], matcher, order) == 'Electronic'
    second.fields['genre'] = 'Electronic'
    assert enrichment_genres.agreed_choice([first, second], matcher, order) == ('Electronic', 'itunes')
    assert second.genre_tags == ('Electronica',)


def test_sole_provider_and_equal_support_follow_the_waterfall():
    assert selected_genre({'itunes': ['Electronica']}, ('musicbrainz', 'itunes')) == ('Electronica', 'itunes')
    assert selected_genre({'musicbrainz': ['Rock', 'Indie Rock'],
                           'itunes': ['Indie Rock', 'Rock']},
                          ('musicbrainz', 'itunes')) == ('Rock', 'musicbrainz')
    assert selected_genre({'musicbrainz': ['Trip Hop'], 'itunes': ['Electronica']},
                          ('musicbrainz', 'itunes')) == ('Trip Hop', 'musicbrainz')


def test_reported_broad_parent_joins_indie_rock_and_rock():
    assert selected_genre({'musicbrainz': ['Indie Rock'], 'itunes': ['Rock']},
                          ('musicbrainz', 'itunes')) == ('Rock', 'itunes')


def test_reviewed_wikidata_electronic_label_agrees_with_recording_evidence():
    # These are the retained recording tags for Dan Deacon's When I Was Done
    # Dying; the pre-alias answer uses iTunes' broad Alternative label.
    order = ('musicbrainz', 'itunes', 'wikidata')
    before = {'musicbrainz': ['Electronic', 'Experimental', 'Indie Rock'],
              'itunes': ['Alternative Rock']}
    assert selected_genre(before, order) == ('Alternative Rock', 'itunes')
    assert selected_genre({**before, 'wikidata': ['electronic music']}, order) == (
        'Electronic', 'musicbrainz')
