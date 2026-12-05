"""Exact Wikidata identities, shared acquisition and ordinary enrichment persistence."""
import gzip
import io
import json
import urllib.error
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import pytest

from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.integrations.wikidata import WikidataIAO, MAX_ROWS, USER_AGENT
from yt_playlist.providers import enrichment, musicbrainz, waterfall, wikidata

pytestmark = pytest.mark.usefixtures('canonical_genre_matcher')

RECORDING = '4319c60c-53ac-4aee-af47-483636b72d1b'
ARTIST = '83d91898-7763-47d7-b03b-b92132375c47'
OTHER = '87e5b4b2-8af7-4d3b-81df-fc4db5ad541f'
TRACK = {'mb_recording_id': RECORDING, 'title': 'Song', 'artist': 'Artist'}


def binding(identity=RECORDING, *, entity='Q1', genre='rock music'):
    row = {'item': {'type': 'uri', 'value': f'http://www.wikidata.org/entity/{entity}'},
           'mbid': {'type': 'literal', 'value': identity}}
    if genre is not None:
        row.update(genre={'type': 'uri', 'value': 'http://www.wikidata.org/entity/Q11399'},
                   genreLabel={'type': 'literal', 'xml:lang': 'en', 'value': genre})
    return row


def install(monkeypatch, fetch, *, clock=None):
    clock = clock if clock is not None else [1000.0]

    def open_request(request, **kwargs):
        rows = fetch(request, **kwargs)
        response = io.BytesIO(gzip.compress(json.dumps({'results': {'bindings': rows}}).encode()))
        response.headers = {'Content-Encoding': 'gzip'}
        return response

    iao = WikidataIAO(open_fn=open_request, now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0],
                      pacer=SimpleNamespace(wait=lambda: None))
    monkeypatch.setattr(wikidata, '_iao', iao)
    return iao


def details(**changes):
    return {'id': RECORDING, 'title': 'Song', 'artist-credit': [
        {'name': 'Artist', 'artist': {'id': ARTIST, 'name': 'Artist'}}], **changes}


@pytest.fixture(autouse=True)
def no_work_relationship(monkeypatch):
    # These recording/artist tests have no song-level relationship. Work
    # fallback behavior and real IAO response sharing have their own checks.
    monkeypatch.setattr(musicbrainz, 'enrichment_details', lambda *a, **kw: details(relations=[]))


def test_recording_genre_uses_shared_matcher_and_retains_source(store, monkeypatch):
    calls = []
    install(monkeypatch, lambda request, **kw: calls.append(request) or [binding()])
    monkeypatch.setattr(musicbrainz, 'recording_details', Mock(side_effect=AssertionError('Unneeded artist lookup')))
    result = wikidata.probe(TRACK, store)
    assert result.genre_tags == ('rock music',)
    observation = result.observations[0].payload()
    assert observation['scope'] == 'recording' and observation['entity_id'] == 'Q1'
    assert observation['value'] == [{'id': 'Q11399', 'name': 'rock music'}]
    assert observation['match_evidence']['recording_mbid'] == RECORDING
    assert wikidata.available(store)
    assert calls[0].get_header('User-agent') == USER_AGENT
    assert calls[0].get_header('Accept-encoding') == 'gzip'
    query = parse_qs(urlsplit(calls[0].full_url).query)['query'][0]
    assert 'wdt:P4404' in query and RECORDING in query and f'LIMIT {MAX_ROWS}' in query


def test_all_claims_in_a_complete_response_are_retained():
    rows = []
    for number in range(MAX_ROWS - 1):
        row = binding(genre=f'genre {number}')
        row['genre']['value'] = f'http://www.wikidata.org/entity/Q{1000 + number}'
        rows.append(row)
    result = wikidata.project(rows, RECORDING)
    tags = result.observations[0].value
    assert len(tags) == MAX_ROWS - 1
    assert tags[-1] == {'id': 'Q1127', 'name': 'genre 127'}


def test_unmapped_claim_stays_saved_without_a_selected_genre(store, monkeypatch):
    install(monkeypatch, lambda *args, **kwargs: [binding(genre='Space Jelly')])
    entry = store.tracks.upsert_track('unmapped-wikidata', 'Song', 'Artist', None, 200,
                                      thumbnail='https://example.test/art')
    store.enrichment.apply_provider_fields(entry, 'musicbrainz', {'mb_recording_id': RECORDING})
    item = store.tracks.track_for_waterfall(entry)

    assert waterfall.run_waterfall(store, [item], [{'name': 'wikidata', 'enabled': True}],
                                  lambda event: None, run_id='unmapped-wikidata') == [entry]

    assert store.tracks.get_track_enrichment(entry)[0] in (None, '')
    observed = [row for row in store.enrichment_state.metadata_observations(item['identity_key'])
                if row['provider'] == 'wikidata' and row['field'] == 'tags']
    assert len(observed) == 1
    assert observed[0]['value'] == [{'id': 'Q11399', 'name': 'Space Jelly'}]
    assert observed[0]['provenance']['delivery_id'] == 'unmapped-wikidata'


def test_artist_claims_do_not_classify_a_track(store, monkeypatch):
    calls = []

    def fetch(request, **kwargs):
        query = parse_qs(urlsplit(request.full_url).query)['query'][0]
        calls.append(query)
        return [binding(ARTIST, entity='Q2', genre='jazz')] if 'P434' in query else []

    install(monkeypatch, fetch)
    monkeypatch.setattr(musicbrainz, 'recording_details', Mock(side_effect=AssertionError('Artist lookup')))
    result = wikidata.probe(TRACK, store)
    assert result.fields == {}
    assert len(calls) == 1


def test_known_artist_credit_does_not_supply_track_genre(store, monkeypatch):
    tid = store.tracks.upsert_track('saved', 'Song', 'Artist', None, 200)
    store.enrichment.apply_provider_fields(tid, 'musicbrainz', {'mb_recording_id': RECORDING,
        'artist_credits': [{'name': 'Artist', 'id': ARTIST, 'provider': 'musicbrainz'}]})
    artist = store.artists.track_credits(tid)[0]['artist_id']
    store.artists.repository.add_provider(artist, 'wikidata', 'Q2')
    calls = []

    def fetch(request, **kwargs):
        query = parse_qs(urlsplit(request.full_url).query)['query'][0]
        calls.append(query)
        return [binding(ARTIST, entity='Q2', genre='jazz')] if 'wdt:P434' in query else []

    install(monkeypatch, fetch)
    monkeypatch.setattr(musicbrainz, 'recording_details', Mock(side_effect=AssertionError('Known credit refetched')))
    result = wikidata.probe(store.tracks.track_for_waterfall(tid), store)
    assert result.fields == {}
    assert all('wdt:P434' not in query for query in calls)
    assert store.artists.enrichment_artist(tid, OTHER) is None
    store.artists.repository.mark_ambiguity(artist)
    assert store.artists.enrichment_artist(tid, RECORDING) is None


@pytest.mark.parametrize('recording', [details(id=OTHER), details(title='Other song'),
    details(**{'artist-credit': [{'artist': {'id': ARTIST, 'name': 'Someone else'}}]})])
def test_unverified_recording_cannot_supply_artist_fallback(store, monkeypatch, recording):
    calls = []
    install(monkeypatch, lambda request, **kw: calls.append(request) or [])
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *a, **k: recording)
    assert wikidata.probe(TRACK, store).fields == {}
    assert len(calls) == 1


@pytest.mark.parametrize('rows', [[binding(entity='Q1'), binding(entity='Q2')],
    [binding(OTHER)], [binding()] * MAX_ROWS, [binding(genre='unrecognized genre')]])
def test_ambiguous_mismatched_truncated_or_unsupported_claims_do_not_use_artist(store, monkeypatch, rows):
    install(monkeypatch, lambda *a, **k: rows)
    monkeypatch.setattr(musicbrainz, 'recording_details', Mock(side_effect=AssertionError('Unsafe artist fallback')))
    assert wikidata.probe(TRACK, store).fields == {}


def test_remix_does_not_inherit_artist_genre(store, monkeypatch):
    install(monkeypatch, lambda *a, **k: [])
    monkeypatch.setattr(musicbrainz, 'recording_details', Mock(side_effect=AssertionError('Remix fallback')))
    assert wikidata.probe({**TRACK, 'title': 'Song (Artist Remix)'}, store).fields == {}


@pytest.mark.parametrize('value', [None, '', 'not-an-id'])
def test_missing_identifier_is_deferred_without_network(monkeypatch, value):
    install(monkeypatch, lambda *a, **k: pytest.fail('Lookup without identity'))
    result = wikidata.probe({**TRACK, 'mb_recording_id': value})
    assert result.fields == {} and result.deferred_reason


@pytest.mark.parametrize('body', [b'not json', b'{"error":"timeout"}',
    b'{"results":{"bindings":{}}}', b'{"results":{"bindings":[{}]}}'])
def test_malformed_response_stays_pending_and_can_recover(monkeypatch, body):
    clock, calls = [1000.0], []

    def fetch(request, **kwargs):
        calls.append(request)
        response = io.BytesIO(body if len(calls) == 1 else json.dumps(
            {'results': {'bindings': [binding()]}}).encode())
        response.headers = {}
        return response

    iao = WikidataIAO(open_fn=fetch, now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0],
                      pacer=SimpleNamespace(wait=lambda: None))
    with pytest.raises(IntegrationUnavailable):
        iao.genres('recording', RECORDING)
    assert iao.availability().ready(clock[0])  # One bad answer does not block other identities.
    clock[0] += 30
    assert iao.genres('recording', RECORDING) == [binding()]


def test_egress_permits_only_bounded_bodyless_queries(tmp_path):
    from yt_playlist.egress import BlockedHost, EgressGuard, host_allowed
    from yt_playlist.integrations.wikidata import API
    guard = EgressGuard(log_path=tmp_path / 'network.log')
    assert not host_allowed('query.wikidata.org')
    query = API + '?query=identifier-query&format=json'
    assert guard.gate(query, method='GET', via='test') == ('query.wikidata.org', '/sparql')
    for url, method, body in [(query, 'POST', None), (query, 'GET', b'data'),
        (query.replace('https:', 'http:'), 'GET', None), (query + '#fragment', 'GET', None),
        (query.replace('/sparql?', '/other?'), 'GET', None), (API, 'GET', None),
        (query.replace('query.wikidata.org', 'user@query.wikidata.org'), 'GET', None),
        (query + 'x' * 4096, 'GET', None)]:
        with pytest.raises(BlockedHost):
            guard.gate(url, method=method, body=body, via='test')


def test_existing_exact_link_restricts_identity_and_is_checked(store, monkeypatch):
    calls = []
    install(monkeypatch, lambda request, **kw: calls.append(request) or [binding()])
    assert wikidata.probe({**TRACK, 'wikidata_recording_id': 'https://www.wikidata.org/wiki/Q1'}, store).genre_tags
    query = parse_qs(urlsplit(calls[0].full_url).query)['query'][0]
    assert 'VALUES ?item { wd:Q1 }' in query
    assert wikidata.project([binding()], RECORDING, entity='Q2').fields == {}


def test_shared_artist_cache_returns_detached_evidence_and_expires(monkeypatch):
    calls, clock = [], [1000.0]
    iao = install(monkeypatch, lambda request, **kw: calls.append(request) or [binding(ARTIST)], clock=clock)
    first = iao.genres('artist', ARTIST)
    first[0]['genreLabel']['value'] = 'changed'
    assert iao.genres('artist', ARTIST)[0]['genreLabel']['value'] == 'rock music'
    assert len(calls) == 1
    clock[0] += 86400
    iao.genres('artist', ARTIST)
    assert len(calls) == 2


def test_misses_are_cached_briefly(monkeypatch):
    calls, clock = [], [1000.0]
    iao = install(monkeypatch, lambda request, **kw: calls.append(request) or [], clock=clock)
    assert iao.genres('artist', ARTIST) == []
    assert iao.genres('artist', ARTIST) == []
    assert len(calls) == 1
    clock[0] += 3600
    assert iao.genres('artist', ARTIST) == []
    assert len(calls) == 2


def test_throttle_persists_and_other_provider_still_finishes(store, monkeypatch):
    calls = []

    def throttled(request, **kwargs):
        calls.append(request)
        raise urllib.error.HTTPError(request.full_url, 429, 'busy', {'Retry-After': '120'}, None)

    install(monkeypatch, throttled)
    tid = store.tracks.upsert_track('video', 'Song', 'Artist', None, 200)
    store.enrichment.apply_provider_fields(tid, 'musicbrainz', {'mb_recording_id': RECORDING})
    item = store.tracks.track_for_waterfall(tid)
    other = SimpleNamespace(name='other', available=lambda s: True, tripped=lambda: False,
        probe=lambda *a: waterfall.base.EnrichmentResult('other', {'year': '1999'}))
    monkeypatch.setattr(waterfall, '_resolve_art', lambda *a: None)
    assert waterfall.run_waterfall(store, [item], [
        {'name': 'wikidata', 'enabled': True}, {'name': 'other', 'enabled': True}], lambda e: None,
        registry={'wikidata': wikidata, 'other': other}, now_fn=lambda: 1000) == []
    state = store.enrichment_state.enrichment_provider_state(item['recording_id'])
    assert state['wikidata']['status'] == 'retry'
    assert state['wikidata']['retry_at'] == 1120
    assert state['other']['status'] == 'found'
    assert store.enrichment_state.integration_cooldown('wikidata')['retry_at'] == 1120
    restarted = WikidataIAO(open_fn=lambda *a, **k: pytest.fail('Request during persisted cooldown'),
        now_fn=lambda: 1000, pacer=SimpleNamespace(wait=lambda: None))
    with restarted.context(store.enrichment_state), pytest.raises(IntegrationUnavailable):
        restarted.genres('artist', ARTIST)
    assert len(calls) == 1


def test_regular_enrichment_selects_single_track_provider_genre(store, monkeypatch):
    install(monkeypatch, lambda *a, **k: [binding()])
    tid = store.tracks.upsert_track('video', 'Song', 'Artist', None, 200)
    store.enrichment.apply_provider_fields(tid, 'musicbrainz', {'mb_recording_id': RECORDING})
    item = store.tracks.track_for_waterfall(tid)
    monkeypatch.setattr(waterfall, '_resolve_art', lambda *a: None)
    done = waterfall.run_waterfall(store, [item], [{'name': 'wikidata', 'enabled': True}],
        lambda e: None, now_fn=lambda: 1000, run_id='wikidata-provenance')
    assert done == [tid]
    assert store.tracks.get_track_enrichment(tid)[0] == 'Rock'
    state = store.enrichment_state.enrichment_provider_state(item['recording_id'])['wikidata']
    assert state['status'] == 'found' and state['fields'] == {'genre': 'Rock'}
    observations = store.enrichment_state.metadata_observations(item['identity_key'])
    assert any(row['provider'] == 'wikidata' and row['provenance']['scope'] == 'recording'
               and row['provenance']['delivery_id'] == 'wikidata-provenance'
               and row['provenance']['source_path'] == 'P136'
               and row['value'] == [{'id': 'Q11399', 'name': 'rock music'}]
               for row in observations)
    assert waterfall.REGISTRY['wikidata'] is wikidata
    config = enrichment.load_config(store)
    assert next(row for row in config if row['name'] == 'wikidata')['enabled']
    assert [row['name'] for row in config].index('wikidata') > [row['name'] for row in config].index('musicbrainz')


def test_adding_wikidata_schedules_it_without_repeating_musicbrainz(store, monkeypatch):
    from tests.test_provider_coverage import config, worker
    store.genres.set_genres(['Rock'])
    install(monkeypatch, lambda *a, **k: [binding()])
    calls = []
    brainz = SimpleNamespace(name='musicbrainz', available=lambda s: True, tripped=lambda: False,
        probe=lambda track, s: calls.append(track['id']) or waterfall.base.EnrichmentResult(
            'musicbrainz', {'mb_recording_id': RECORDING, 'year': '1999', 'genre': 'Rock'}))
    tid = store.tracks.upsert_track('saved', 'Song', 'Artist', None, 200)
    monkeypatch.setattr(waterfall, '_resolve_art', lambda *a: None)
    monkeypatch.setattr(musicbrainz, 'recording_details', Mock(side_effect=AssertionError('Unneeded fallback')))
    config(store, {'musicbrainz'})
    run = worker(store, [brainz, wikidata])
    assert run.drain_once() == 1
    assert store.tracks.get_track_enrichment(tid)[0] == 'Rock'
    config(store, {'musicbrainz', 'wikidata'})
    assert run.drain_once() == 1
    assert calls == [tid]
    assert store.tracks.get_track_enrichment(tid) == ('Rock', '1999')
    recording = store.tracks.catalog_subject(tid)['recording_id']
    assert store.enrichment_state.provider_coverage(recording)['wikidata'] == 'found'
    assert run.drain_once() == 0


def test_wikidata_waits_for_id_then_gets_its_first_real_check(store, monkeypatch):
    from tests.test_provider_coverage import config, worker
    calls = []
    install(monkeypatch, lambda request, **kw: calls.append(request) or [binding()])
    monkeypatch.setattr(waterfall, '_resolve_art', lambda *a: None)
    brainz = SimpleNamespace(name='musicbrainz', available=lambda s: True, tripped=lambda: False,
        probe=lambda track, s: waterfall.base.EnrichmentResult('musicbrainz', {}))
    tid = store.tracks.upsert_track('waiting-id', 'Song', 'Artist', None, 200)
    recording = store.tracks.catalog_subject(tid)['recording_id']
    config(store, {'musicbrainz', 'wikidata'})
    run = worker(store, [brainz, wikidata])
    assert run.drain_once() == 1
    assert run.drain_once() == 0
    assert calls == []
    assert 'wikidata' not in store.enrichment_state.enrichment_provider_state(recording, include_previous=True)

    store.enrichment.apply_provider_fields(tid, 'musicbrainz', {'mb_recording_id': RECORDING})
    assert run.drain_once() == 1
    assert len(calls) == 1
    assert store.enrichment_state.provider_coverage(recording)['wikidata'] == 'found'
    assert run.drain_once() == 0


def test_musicbrainz_id_reaches_wikidata_in_the_same_pass(store, monkeypatch):
    from tests.test_provider_coverage import config, worker
    calls = []
    install(monkeypatch, lambda request, **kw: calls.append(request) or [binding()])
    monkeypatch.setattr(waterfall, '_resolve_art', lambda *a: None)
    brainz = SimpleNamespace(name='musicbrainz', available=lambda s: True, tripped=lambda: False,
        probe=lambda track, s: waterfall.base.EnrichmentResult(
            'musicbrainz', {'mb_recording_id': RECORDING}))
    tid = store.tracks.upsert_track('same-pass-id', 'Song', 'Artist', None, 200)
    config(store, {'musicbrainz', 'wikidata'})

    run = worker(store, [brainz, wikidata])
    assert run.drain_once() == 1
    assert len(calls) == 1
    assert store.enrichment_state.provider_coverage(
        store.tracks.catalog_subject(tid)['recording_id'])['wikidata'] == 'found'
    assert run.drain_once() == 0


def test_migration_reopens_only_wikidata_misses_without_current_id_at_check_time(store):
    from yt_playlist.core.migrations import wikidata_prerequisites

    missing = store.tracks.upsert_track('missing-id', 'Missing', 'Artist', None, 200)
    later = store.tracks.upsert_track('later-id', 'Later', 'Artist', None, 200)
    valid = store.tracks.upsert_track('valid-id', 'Valid', 'Artist', None, 200)
    for tid in (missing, later):
        subject = store.tracks.catalog_subject(tid)
        store.enrichment_state.record_enrichment_attempt(
            subject['identity_key'], 'wikidata', {}, now=10)
    store.enrichment.apply_provider_fields(later, 'musicbrainz', {'mb_recording_id': RECORDING}, now=20)
    with store.conn:
        store.conn.execute('INSERT INTO recording_identifiers '
            '(recording_id,scheme,entity_type,value,source,status,observed_at) '
            "VALUES (?,'musicbrainz','recording',?,'musicbrainz','candidate',20)",
            (store.tracks.catalog_subject(later)['recording_id'], RECORDING))
    store.enrichment.apply_provider_fields(valid, 'musicbrainz', {'mb_recording_id': RECORDING}, now=10)
    subject = store.tracks.catalog_subject(valid)
    store.enrichment_state.record_enrichment_attempt(
        subject['identity_key'], 'wikidata', {}, now=20)

    wikidata_prerequisites.install(store.conn, None)
    states = {tid: store.enrichment_state.enrichment_provider_state(
        store.tracks.catalog_subject(tid)['recording_id'], include_previous=True)
        for tid in (missing, later, valid)}
    assert 'wikidata' not in states[missing]
    assert 'wikidata' not in states[later]
    assert states[valid]['wikidata']['status'] == 'no_match'
    queued = [tuple(store.conn.execute(
        'SELECT status,queued FROM enrichment_provider_state WHERE recording_id=? AND provider=?',
        (store.tracks.catalog_subject(tid)['recording_id'], 'wikidata')).fetchone())
        for tid in (missing, later, valid)]
    assert queued == [('queued', 1), ('queued', 1), ('no_match', 0)]
