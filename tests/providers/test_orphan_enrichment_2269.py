"""Focused tests for #2269 genre aliases, last-resort release/artist fallback, and YouTube lookup cleaning."""
import io
import json
from unittest.mock import Mock

import pytest

from yt_playlist.providers import enrichment_genres, provider_acquisition
from yt_playlist.integrations.deezer import DeezerIAO
from yt_playlist.integrations.itunes import ITunesIAO
from yt_playlist.providers import discogs, genres, musicbrainz, waterfall
from yt_playlist.providers.base import EnrichmentResult, MetadataObservation
from yt_playlist.util.matching import artist_matches, lookup_title, primary_artist, recording_title

pytestmark = pytest.mark.usefixtures('canonical_genre_matcher')


def test_new_exact_aliases_and_safe_compound_fallback_labels():
    assert genres.match_tag('Alternativo') == 'Alternative Rock'
    assert genres.match_tag('Contemporary Singer/Songwriter') == 'Singer-Songwriter'
    # Strict matcher still keeps compound storefront buckets unmapped.
    assert genres.match_tag('Hip-Hop/Rap') is None

    # Last-resort fallback resolves safe slash-compound provider buckets without merging multi-family umbrellas.
    assert enrichment_genres.fallback_labels(['Funk / Soul'], None) == ['Funk']
    assert enrichment_genres.fallback_labels(['Rap/Hip Hop'], None) == ['Hip Hop']
    assert enrichment_genres.fallback_labels(['IDM/Experimental'], None) == ['IDM']
    assert enrichment_genres.fallback_labels(['Folk, World, & Country'], None) == []


def test_fallback_choice_tier_precedence_compilation_exclusion_and_remix_guard():
    # Tier 1: verified non-compilation Discogs release beats Tier 2 artist tags.
    discogs_album = MetadataObservation(
        scope='release', entity_id='1430249', field='tags', kind='reported',
        value=[{'kind': 'style', 'name': 'Trance'}, {'kind': 'genre', 'name': 'Electronic'}],
        source_path='releases:styles+genres',
        match_evidence={'basis': 'exact_release_title', 'release_title': 'Sash! - Adelante',
                        'input_artist': 'Sash!', 'compilation': False},
    )
    lastfm_artist = MetadataObservation(
        scope='artist', entity_id='artist-1', field='tags', kind='reported',
        value=[{'name': 'Eurodance'}], source_path='artist.gettoptags', match_evidence={},
    )
    results = [
        EnrichmentResult('discogs', {}, (discogs_album,)),
        EnrichmentResult('lastfm', {}, (lastfm_artist,)),
    ]
    chosen = enrichment_genres.fallback_choice(
        results, (), None, ('lastfm', 'discogs'), title='Adelante', artist='Sash!')
    assert chosen[:3] == ('Trance', 'discogs', 'Trance')

    # Compilation releases (Discogs Various / compilation or Deezer compile) must be excluded from Tier 1.
    discogs_comp = MetadataObservation(
        scope='release', entity_id='999', field='tags', kind='reported',
        value=[{'kind': 'style', 'name': 'Trance'}],
        source_path='releases:styles+genres',
        match_evidence={'basis': 'verified_tracklist', 'release_title': 'Various - Club Hits',
                        'input_artist': 'Sash!', 'compilation': True},
    )
    deezer_comp = MetadataObservation(
        scope='release', entity_id='888', field='tags', kind='reported',
        value=[{'name': 'Dance'}], source_path='album:genres',
        match_evidence={'method': 'verified_track', 'title_artist_match': True, 'record_type': 'compile'},
    )
    chosen_comp = enrichment_genres.fallback_choice(
        [EnrichmentResult('discogs', {}, (discogs_comp,)), EnrichmentResult('deezer', {}, (deezer_comp,))],
        (), None, ('discogs', 'deezer'), title='Adelante', artist='Sash!')
    assert chosen_comp is None

    # Tier 2: verified artist tags apply for non-remix tracks, but NEVER for remixes.
    chosen_artist = enrichment_genres.fallback_choice(
        [EnrichmentResult('lastfm', {}, (lastfm_artist,))],
        (), None, ('lastfm',), title='Adelante', artist='Sash!')
    assert chosen_artist[:3] == ('Eurodance', 'lastfm', 'Eurodance')

    chosen_remix = enrichment_genres.fallback_choice(
        [EnrichmentResult('lastfm', {}, (lastfm_artist,))],
        (), None, ('lastfm',), title='Adelante (Club Remix)', artist='Sash!')
    assert chosen_remix is None


def test_youtube_video_noise_stripped_while_preserving_performance_qualifiers():
    assert recording_title("93 'Til Infinity (Official Video)") == "93 til infinity"
    assert recording_title("Block Rockin' Beats (Official Music Video)") == "block rockin beats"
    assert recording_title("Song [Official Audio]") == "song"
    assert recording_title("Song (Lyric Video)") == "song"
    # Live, remix, and edit qualifiers remain strictly preserved.
    assert recording_title("Edge Hill (Live at Brixton)") == "edge hill live at brixton"
    assert recording_title("Song (Club Remix)") == "song club remix"
    assert lookup_title("Swimmers (feat. Jem Cooke)", strip_feat=True) == "Swimmers"
    assert primary_artist("Miss Monique, Henri Bergmann, Mario Eighta") == "Miss Monique"
    assert artist_matches("Miss Monique, Henri Bergmann, Mario Eighta", ("Miss Monique",))
    assert not artist_matches("Björk", ("A Tribute to Björk",))


def test_itunes_and_deezer_lookup_clean_youtube_titles_feat_and_multi_artist():
    # iTunes: Official Video + feat. + comma-joined multi-artist
    itunes_req = Mock()
    pace = Mock()

    def itunes_open(request, timeout=None):
        url = request.full_url
        if 'Miss+Monique+17' in url:
            body = {'resultCount': 1, 'results': [{
                'kind': 'song', 'trackId': 101, 'trackName': '17',
                'artistName': 'Miss Monique', 'collectionName': '17 - Single',
                'trackTimeMillis': 240_000, 'primaryGenreName': 'Electronic',
            }]}
        elif 'Souls+Of+Mischief+93' in url and 'Official' not in url:
            body = {'resultCount': 1, 'results': [{
                'kind': 'song', 'trackId': 102, 'trackName': "93 'Til Infinity",
                'artistName': 'Souls Of Mischief', 'collectionName': "93 'Til Infinity",
                'trackTimeMillis': 286_000, 'primaryGenreName': 'Hip-Hop',
            }]}
        elif 'Zero+7+Swimmers' in url and 'feat' not in url:
            body = {'resultCount': 1, 'results': [{
                'kind': 'song', 'trackId': 103, 'trackName': 'Swimmers',
                'artistName': 'Zero 7', 'collectionName': 'Swimmers - Single',
                'trackTimeMillis': 250_000, 'primaryGenreName': 'Electronic',
            }]}
        else:
            body = {'resultCount': 0, 'results': []}
        return io.BytesIO(json.dumps(body).encode())

    itunes_req.side_effect = itunes_open
    iao = ITunesIAO(open_fn=itunes_req, pacer=pace, now_fn=lambda: 1000.0, monotonic_fn=lambda: 1000.0)
    assert iao.lookup("93 'Til Infinity (Official Video)", 'Souls Of Mischief', duration=286).id == 102
    assert iao.lookup('Swimmers (feat. Jem Cooke)', 'Zero 7', duration=250).id == 103
    assert iao.lookup('17', 'Miss Monique, Henri Bergmann, Mario Eighta', duration=240).id == 101

    # Deezer: comma-joined multi-artist fallback + release_record_type preserved
    def deezer_open(request, timeout=None):
        url = request.full_url
        if '/search/track' in url:
            if 'Miss+Monique' in url and 'Henri' not in url:
                body = {'data': [{'id': 77, 'title': '17', 'artist': {'name': 'Miss Monique'}}]}
            else:
                body = {'data': []}
        elif '/track/77' in url:
            body = {'id': 77, 'title': '17', 'duration': 240, 'bpm': 124,
                    'artist': {'name': 'Miss Monique'},
                    'contributors': [{'name': 'Miss Monique'}, {'name': 'Henri Bergmann'}],
                    'album': {'id': 500}}
        elif '/album/500' in url:
            body = {'id': 500, 'title': '17', 'record_type': 'album',
                    'artist': {'name': 'Miss Monique'},
                    'genres': {'data': [{'name': 'Electronic'}]}}
        else:
            body = {'data': []}
        return io.BytesIO(json.dumps(body).encode())

    dz = DeezerIAO(open_fn=deezer_open, pacer=pace, now_fn=lambda: 1000.0, monotonic_fn=lambda: 1000.0)
    facts = dz.lookup('17', 'Miss Monique, Henri Bergmann, Mario Eighta', duration=240)
    assert facts['bpm'] == 124.0
    assert facts['release_record_type'] == 'album'


def test_discogs_and_musicbrainz_fallback_on_multi_artist_and_video_noise():
    queries = []

    def search_discogs(query, tok):
        queries.append(query)
        if query == 'Souls Of Mischief 93 \'Til Infinity':
            return [{'id': 5, 'title': "Souls Of Mischief - 93 'Til Infinity", 'year': '1993'}]
        if query == 'Miss Monique 17':
            return [{'id': 6, 'title': 'Miss Monique - 17', 'year': '2024'}]
        return []

    year1 = provider_acquisition.discogs_enrich(
        discogs, search_discogs, lambda *a, **kw: {}, "93 'Til Infinity (Official Video)", 'Souls Of Mischief', 'tok')
    assert year1 == '1993'
    year2 = provider_acquisition.discogs_enrich(
        discogs, search_discogs, lambda *a, **kw: {}, '17', 'Miss Monique, Henri Bergmann', 'tok')
    assert year2 == '2024'

    mb_queries = []

    def search_mb(title, artist):
        mb_queries.append((title, artist))
        if artist == 'Miss Monique' and title == '17':
            return [{'id': 'mb-17', 'title': '17', 'artist-credit': [{'name': 'Miss Monique'}]}]
        return []

    recs = provider_acquisition.musicbrainz_search(
        musicbrainz, search_mb, '17 (Official Video)', 'Miss Monique, Henri Bergmann')
    assert [r['id'] for r in recs] == ['mb-17']


def test_waterfall_applies_last_resort_release_and_artist_fallbacks_without_overriding_track_genres(store):
    class ObsProvider:
        def __init__(self, name, by_title):
            self.name = name
            self._by_title = by_title
            self.calls = 0

        def probe(self, track, _store):
            self.calls += 1
            return self._by_title[track['title']]

        def available(self, _store):
            return True

        def tripped(self):
            return False

    def make_track(vid, title, artist):
        tid = store.tracks.upsert_track(vid, title, artist, None, 240)
        return {'id': tid, 'video_id': vid, 'title': title, 'artist': artist, 'mb_recording_id': None}

    t_release = make_track('v_rel', 'Adelante', 'Sash!')
    t_track = make_track('v_trk', 'Hyperballad', 'Bjork')
    t_remix = make_track('v_rmx', 'Adelante (Club Remix)', 'Sash!')

    dc_release_obs = MetadataObservation(
        scope='release', entity_id='1430249', field='tags', kind='reported',
        value=[{'kind': 'style', 'name': 'Trance'}, {'kind': 'genre', 'name': 'Electronic'}],
        source_path='releases:styles+genres',
        match_evidence={'basis': 'exact_release_title', 'release_title': 'Sash! - Adelante',
                        'input_artist': 'Sash!', 'compilation': False},
    )
    lf_artist_obs = MetadataObservation(
        scope='artist', entity_id='artist-sash', field='tags', kind='reported',
        value=[{'name': 'Eurodance'}], source_path='artist.gettoptags', match_evidence={},
    )

    dc = ObsProvider('discogs', {
        'Adelante': EnrichmentResult('discogs', {'year': '1999'}, (dc_release_obs,)),
        'Hyperballad': EnrichmentResult('discogs', {'year': '1995'}, (dc_release_obs,)),
        'Adelante (Club Remix)': EnrichmentResult('discogs', {}, ()),
    })
    lf = ObsProvider('lastfm', {
        'Adelante': EnrichmentResult('lastfm', {}, (lf_artist_obs,)),
        'Hyperballad': EnrichmentResult('lastfm', {'genre': 'Art Pop'}, (lf_artist_obs,), genre_tags=('Art Pop',)),
        'Adelante (Club Remix)': EnrichmentResult('lastfm', {}, (lf_artist_obs,)),
    })
    cfg = [
        {'name': 'discogs', 'label': 'Discogs', 'enabled': True},
        {'name': 'lastfm', 'label': 'Last.fm', 'enabled': True},
    ]
    events = []
    waterfall.run_waterfall(store, [t_release, t_track, t_remix], cfg, events.append,
                            registry={'discogs': dc, 'lastfm': lf}, include_artwork=False)

    # Track with zero track-level genre receives Tier 1 non-compilation Discogs release fallback.
    assert store.tracks.get_track_enrichment(t_release['id']) == ('Trance', '1999')
    # Track with genuine track-level genre keeps it untouched.
    assert store.tracks.get_track_enrichment(t_track['id']) == ('Art Pop', '1995')
    # Remix track does NOT inherit Tier 2 artist tags.
    assert not store.tracks.get_track_enrichment(t_remix['id'])[0]

    # A previously enriched track with stored release observations and no genre recovers with 0 API calls.
    t_stored = make_track('v_stored', 'Job Site', 'The Motet')
    stored_obs = MetadataObservation(
        scope='release', entity_id='22999', field='tags', kind='reported',
        value=[{'kind': 'genre', 'name': 'Funk / Soul'}],
        source_path='releases:styles+genres',
        match_evidence={'basis': 'verified_tracklist', 'release_title': 'The Motet - The Motet',
                        'input_artist': 'The Motet', 'compilation': False},
    )
    key_stored = store.tracks.catalog_subject(t_stored['id'])['identity_key']
    store.enrichment_state.record_metadata_observations(
        t_stored['id'], 'discogs', (stored_obs,), run_id='prev-run', now=100.0)
    store.enrichment_state.record_enrichment_attempt(
        key_stored, 'discogs', {'year': '2014'}, retry=False, video_id='v_stored', now=100.0,
        providers=['discogs', 'lastfm'], run_id='prev-run',
    )
    store.enrichment_state.record_enrichment_attempt(
        key_stored, 'lastfm', {}, retry=False, video_id='v_stored', now=100.0,
        providers=['discogs', 'lastfm'], run_id='prev-run',
    )
    dc_calls_before, lf_calls_before = dc.calls, lf.calls
    waterfall.run_waterfall(store, [t_stored], cfg, events.append,
                            registry={'discogs': dc, 'lastfm': lf},
                            reuse_completed=True, include_artwork=False)
    assert (dc.calls, lf.calls) == (dc_calls_before, lf_calls_before)
    assert store.tracks.get_track_enrichment(t_stored['id'])[0] == 'Funk'
