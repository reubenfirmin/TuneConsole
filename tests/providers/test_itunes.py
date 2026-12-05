"""Exercise iTunes Search at the HTTP boundary and through the normal queue."""
import io
import json
import logging
import urllib.error
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import pytest

from tests.metadata_provenance_support import metadata_provenance
from yt_playlist.enrich.enrich_worker import EnrichWorker
from yt_playlist.integrations.itunes import ITunesIAO, MIN_INTERVAL, SEARCH_URL, TIMEOUT_S
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.providers import acousticbrainz, deezer, discogs, itunes, lastfm, musicbrainz
from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.providers.waterfall import run_waterfall
from yt_playlist.repos import metadata_writes

pytestmark = pytest.mark.usefixtures('canonical_genre_matcher')


def song(track_id=42, **fields):
    return {'kind': 'song', 'trackId': track_id, 'trackName': 'Café', 'artistName': 'Björk',
            'trackTimeMillis': 200_100, 'primaryGenreName': 'Electronic', **fields}


def response(*songs):
    return io.BytesIO(json.dumps({'resultCount': len(songs), 'results': songs}).encode())


@pytest.fixture
def lookup(monkeypatch):
    request = Mock()
    pace = Mock()
    clock = [1000.0]
    monkeypatch.setattr(itunes, '_iao', ITunesIAO(open_fn=request, pacer=pace,
                                               now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0]))
    return request, pace, clock


def test_search_is_bounded_to_the_us_storefront_and_reuses_fresh_results(lookup):
    request, pace, _clock = lookup
    request.return_value = response(song(), song(), song(43, trackName='Café (Live)'))
    track = {'title': 'Cafe', 'artist': 'Bjork', 'duration_s': 201}
    assert itunes.probe(track).genre_tags == ('Electronic',)
    assert itunes.probe(track).genre_tags == ('Electronic',)
    request.assert_called_once()
    pace.wait.assert_called_once()
    req = request.call_args.args[0]
    assert req.get_method() == 'GET'
    assert request.call_args.kwargs == {'timeout': TIMEOUT_S}
    endpoint, query = req.full_url.split('?', 1)
    assert endpoint == SEARCH_URL
    assert parse_qs(query) == {'term': ['Bjork Cafe'], 'country': ['US'], 'limit': ['20'],
                               'media': ['music'], 'entity': ['song']}
    assert MIN_INTERVAL > 60 / 20


def test_failed_query_waits_until_deadline_without_blocking_another_query(lookup):
    request, pace, clock = lookup
    request.side_effect = [io.BytesIO(b'{}'), response(song()), response(song())]
    adapter = itunes._iao

    with pytest.raises(IntegrationUnavailable) as failed:
        adapter.search('Café', 'Björk')
    assert failed.value.retry_at == 1030 and not failed.value.outage

    clock[0] = 1029
    with pytest.raises(IntegrationUnavailable) as deferred:
        adapter.search('Café', 'Björk')
    assert deferred.value.retry_at == 1030 and not deferred.value.outage
    assert request.call_count == 1 and pace.wait.call_count == 1

    assert adapter.search('Other', 'Artist')
    assert request.call_count == 2
    clock[0] = 1030
    assert adapter.search('Café', 'Björk')
    assert request.call_count == 3 and pace.wait.call_count == 3


@pytest.mark.parametrize('songs', [
    (),
    (song(artistName='A Tribute to Björk'),),
    (song(trackName='Café (Remix)'),),
    (song(trackName='Café (Live)'),),
    (song(collectionName='Live at the Hall'),),
    (song(collectionName='Live'),),
    (song(trackTimeMillis=180_000),),
    (song(), song(43)),
    (song(primaryGenreName='Unknown storefront label'),),
    (song(kind='music-video'),),
], ids=['empty', 'cover', 'remix', 'live-title', 'live-collection', 'live-album', 'duration', 'ambiguity',
        'unrecognized-genre', 'video'])
def test_wrong_or_ambiguous_results_supply_no_genre(lookup, songs):
    lookup[0].return_value = response(*songs)
    assert itunes.probe({'title': 'Café', 'artist': 'Björk', 'duration_s': 200}).fields == {}


def test_matches_a_requested_live_version_and_excludes_live_album_for_studio(lookup):
    request = lookup[0]
    live = song(43, trackName='Café (Live at the Hall)', collectionName='Live at the Hall')
    hidden_live = song(44, collectionName='Live at the Hall')
    live_album = song(45, trackName='Café (Live)', collectionName='Live')
    request.side_effect = [response(song(), hidden_live), response(song(), live), response(live_album)]
    track = {'title': 'Café', 'artist': 'Björk', 'duration_s': 200}
    assert itunes.probe(track).genre_tags == ('Electronic',)
    assert itunes.probe({**track, 'title': live['trackName']}).genre_tags == ('Electronic',)
    assert itunes.probe({**track, 'title': live_album['trackName']}).genre_tags == ('Electronic',)


def test_uses_the_known_album_to_resolve_multiple_eligible_song_results(lookup):
    lookup[0].return_value = response(song(collectionName='Original Album'),
                                      song(43, collectionName='Anthology', primaryGenreName='Rock'),
                                      song(44, trackName='Café (Remix)', collectionName='Remixes'))
    track = {'title': 'Café', 'artist': 'Björk', 'duration_s': 200}
    assert itunes.probe({**track, 'album': 'Original Album'}).genre_tags == ('Electronic',)
    assert itunes.probe({**track, 'album': 'Anthology'}).genre_tags == ('Rock',)
    assert itunes.probe({**track, 'album': 'Remixes'}).fields == {}


def test_insomnia_song_replaces_inherited_trip_hop_with_its_own_genre(store, lookup):
    store.genres.set_genres(['Electronica', 'Trip Hop'])
    entry = store.tracks.upsert_track(
        'dn7MnUeHc8I', 'Insomnia (Moody Mix)', 'Faithless',
        'Insomnia (30th Anniversary)', 644, thumbnail='https://example.test/art')
    with store.conn:
        metadata_writes.select(store.conn, entry, 'genre', 'Trip Hop', 'discovery_import')
    lookup[0].return_value = response(song(
        1844381364, trackName='Insomnia (Moody Mix)', artistName='Faithless',
        collectionName='Insomnia (30th Anniversary)', trackTimeMillis=643_707,
        primaryGenreName='Electronica'))

    events = []
    run_waterfall(store, [store.tracks.track_for_waterfall(entry)],
                  [{'name': 'itunes', 'enabled': True}], events.append,
                  registry={'itunes': itunes}, run_id='itunes-provenance')

    assert store.tracks.get_track_enrichment(entry)[0] == 'Electronica'
    assert metadata_provenance(store, entry)['fields']['genre']['source'] == 'itunes'
    assert [event['genre'] for event in events if event['type'] == 'track'] == ['Electronica']
    observed = [row for row in store.enrichment_state.metadata_observations(
        'insomnia moody mix|faithless') if row['provider'] == 'itunes']
    assert len(observed) == 1 and observed[0]['value'] == [{'name': 'Electronica'}]
    provenance = observed[0]['provenance']
    assert provenance['scope'] == 'recording' and provenance['entity_id'] == '1844381364'
    assert provenance['delivery_id'] == 'itunes-provenance'
    assert provenance['source_path'] == 'search:primaryGenreName'
    assert provenance['match_evidence']['input_album'] == 'Insomnia (30th Anniversary)'
    assert provenance['match_evidence']['input_duration_s'] == 644
    assert provenance['match_evidence']['returned_duration_s'] == 643.707


def test_unmapped_song_genre_stays_saved_without_a_selected_genre(store, lookup):
    store.genres.set_genres(['Rock'])
    entry = store.tracks.upsert_track('unmapped-apple', 'Café', 'Björk', None, 200,
                                      thumbnail='https://example.test/art')
    lookup[0].return_value = response(song(primaryGenreName='Space Jelly'))
    item = store.tracks.track_for_waterfall(entry)

    assert run_waterfall(store, [item], [{'name': 'itunes', 'enabled': True}],
                         lambda event: None, registry={'itunes': itunes},
                         run_id='unmapped-itunes') == [entry]

    assert store.tracks.get_track_enrichment(entry)[0] in (None, '')
    observed = [row for row in store.enrichment_state.metadata_observations(item['identity_key'])
                if row['provider'] == 'itunes']
    assert len(observed) == 1 and observed[0]['value'] == [{'name': 'Space Jelly'}]
    assert observed[0]['provenance']['delivery_id'] == 'unmapped-itunes'


@pytest.fixture
def keyless_worker(store, lookup, monkeypatch):
    monkeypatch.setattr(lastfm, 'api_key', lambda _store: None)
    store.genres.set_genres(['Electronic', 'Rock'])

    def genre_probe(provider, labels):
        def probe(track, *_args, **_kwargs):
            genre = labels.get(track['title'])
            return EnrichmentResult(provider.name, {'genre': genre} if genre else {})
        monkeypatch.setattr(provider, 'probe', probe)

    genre_probe(musicbrainz, {'Known': 'Rock'})
    genre_probe(deezer, {})
    genre_probe(discogs, {})
    genre_probe(acousticbrainz, {})
    context = SimpleNamespace(store=store, now_fn=lambda: lookup[2][0], logger=logging.getLogger(__name__),
                              rec_worker=SimpleNamespace(trigger_content_update=Mock()))
    return EnrichWorker(context)


def test_worker_selects_single_song_genre_without_a_lastfm_key(store, lookup, keyless_worker):
    gap = store.tracks.upsert_track('gap', 'Café', 'Björk', None, 200, thumbnail='https://example.test/art')
    known = store.tracks.upsert_track('known', 'Known', 'Björk', None, 200, thumbnail='https://example.test/art')
    wrong = store.tracks.upsert_track('wrong', 'Other', 'Björk', None, 200, thumbnail='https://example.test/art')

    def catalog(req, *, timeout):
        term = parse_qs(urlsplit(req.full_url).query)['term'][0]
        title = term.removeprefix('Björk ')
        return response(song({'Café': 42, 'Known': 43, 'Other': 44}[title],
                             trackName=title if title != 'Other' else 'Other (Remix)',
                             primaryGenreName='Rock' if title == 'Known' else 'Electronic'))

    lookup[0].side_effect = catalog
    assert keyless_worker.drain_once() == 3
    assert metadata_provenance(store, gap)['fields']['genre']['source'] == 'itunes'
    assert store.tracks.get_track_enrichment(gap)[0] == 'Electronic'
    assert store.tracks.get_track_enrichment(known)[0] == 'Rock'
    assert metadata_provenance(store, known)['fields']['genre']['source'] == 'musicbrainz'
    assert not store.tracks.get_track_enrichment(wrong)[0]
    for entry, status in [(gap, 'found'), (known, 'found'), (wrong, 'no_match')]:
        recording = store.tracks.catalog_subject(entry)['recording_id']
        states = store.enrichment_state.provider_coverage(recording)
        assert states['lastfm'] == 'unavailable' and states['itunes'] == status
    assert store.enrichment_reports.repository.provider_findings(gap, 'genre', include_scope=True) == [
        {'provider': 'itunes', 'value': 'Electronic', 'field_scope': 'recording'}]


@pytest.mark.parametrize('failure,retry_at', [('throttle', 1090.0), ('service', 1030.0), ('malformed', 1030.0)])
def test_worker_retries_an_access_failure_and_completes_after_recovery(store, lookup, keyless_worker,
                                                                      failure, retry_at):
    request, _pace, clock = lookup
    entry = store.tracks.upsert_track('gap', 'Café', 'Björk', None, 200, thumbnail='https://example.test/art')
    recording = store.tracks.catalog_subject(entry)['recording_id']
    error = (urllib.error.HTTPError(SEARCH_URL, 429, 'Throttled', {'Retry-After': '90'}, None)
             if failure == 'throttle' else urllib.error.HTTPError(SEARCH_URL, 503, 'Unavailable', {}, None))
    request.side_effect = [io.BytesIO(b'{}') if failure == 'malformed' else error, response(song())]
    assert keyless_worker.drain_once() == 0
    saved = store.enrichment_state.enrichment_provider_state(recording)['itunes']
    assert saved['status'] == 'retry' and saved['retry_at'] == retry_at
    cooldown = store.enrichment_state.integration_cooldown('itunes')
    assert (cooldown['retry_at'] if cooldown else None) == (None if failure == 'malformed' else retry_at)
    clock[0] = retry_at - 1
    assert keyless_worker.drain_once() == 0
    request.assert_called_once()
    clock[0] = retry_at
    assert keyless_worker.drain_once() == 1
    assert store.tracks.get_track_enrichment(entry)[0] == 'Electronic'
    assert store.enrichment_state.integration_cooldown('itunes') is None
