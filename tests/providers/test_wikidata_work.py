"""Song-level Wikidata fallback through normal enrichment and provider access."""
import io
import json
import urllib.error
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.integrations.musicbrainz import MusicBrainzIAO
from yt_playlist.composition.store import Store
from yt_playlist.providers import enrichment, musicbrainz, waterfall, wikidata
from yt_playlist.repos import recording_relationships
from yt_playlist.util import net
from tests.providers.test_wikidata import RECORDING, OTHER, TRACK, binding, details, install

pytestmark = pytest.mark.usefixtures('canonical_genre_matcher')
WORK = '5716b432-aa76-3653-af05-ab558eef84d5'


def performance(work=WORK, title='Song', attributes=None):
    return {'type': 'performance', 'type-id': musicbrainz.PERFORMANCE_RELATION,
            'target-type': 'work', 'direction': 'forward', 'attributes': attributes or [],
            'work': {'id': work, 'title': title}}


def setup(monkeypatch, *, payload=None, direct=None, work=None):
    calls = []

    def fetch(request, **kwargs):
        query = parse_qs(urlsplit(request.full_url).query)['query'][0]
        calls.append(query)
        return (work if work is not None else [binding(WORK, entity='Q2')]) if 'wdt:P435' in query else (direct or [])

    install(monkeypatch, fetch)
    read = Mock(return_value=payload if payload is not None else details(relations=[performance()]))
    monkeypatch.setattr(musicbrainz, 'enrichment_details', read)
    return calls, read


def entry(store, *, genre=None, title='Song'):
    tid = store.tracks.upsert_track('wikidata-work', title, 'Artist', None, 200,
                                    thumbnail='https://example.test/art')
    store.enrichment.apply_provider_fields(tid, 'musicbrainz', {'mb_recording_id': RECORDING})
    if genre:
        store.tracks.set_track_genre(tid, genre)
    return tid, store.tracks.track_for_waterfall(tid)


def test_direct_recognized_claim_stops_before_musicbrainz_and_work(store, monkeypatch):
    calls, read = setup(monkeypatch, direct=[binding()])
    result = wikidata.probe(TRACK, store)
    assert result.genre_tags == ('rock music',)
    assert len(calls) == 1 and 'wdt:P4404' in calls[0]
    read.assert_not_called()


@pytest.mark.parametrize('direct', [[], [binding(genre=None)], [binding(genre='Space Jelly')]])
def test_work_genre_fills_each_direct_coverage_gap(store, monkeypatch, direct):
    calls, read = setup(monkeypatch, direct=direct)
    result = wikidata.probe(TRACK, store)
    assert result.genre_tags == ('rock music',)
    assert len(calls) == 2 and 'wdt:P435' in calls[1] and WORK in calls[1]
    read.assert_called_once_with(RECORDING, store=store)
    observation = next(o.payload() for o in result.observations if o.scope == 'work' and o.field == 'tags')
    assert observation['entity_id'] == 'Q2'
    assert observation['match_evidence']['recording_mbid'] == RECORDING
    assert observation['match_evidence']['work_mbid'] == WORK
    assert observation['match_evidence']['performance']['relation'] == musicbrainz.PERFORMANCE_RELATION


@pytest.mark.parametrize('payload', [details(id=OTHER), details(title='Different song'),
    details(**{'artist-credit': [{'name': 'Other artist', 'artist': {'name': 'Other artist'}}]}),
    details(relations=[]), details(relations=[performance(), performance(OTHER)]),
    details(relations=[performance(attributes=['live'])]),
    details(relations=[performance(attributes=['cover'])]),
    details(relations=[performance(attributes=['live']), performance()]),
    details(relations=[performance(attributes=['cover']), performance()]),
    details(relations=[performance(attributes=['partial'])]),
    details(relations=[performance(attributes=['medley'])]),
    details(relations=[performance()], disambiguation='live, 1985'),
    details(relations=[performance()], disambiguation='cover of another artist')])
def test_unverified_or_altered_performance_does_not_borrow_genre(store, monkeypatch, payload):
    calls, _ = setup(monkeypatch, payload=payload)
    assert not wikidata.probe(TRACK, store).genre_tags
    assert len(calls) == 1


@pytest.mark.parametrize('title', ['Song (Remix)', 'Song (Live)', 'Song (Cover)', 'Song Medley'])
def test_named_version_does_not_borrow_the_unqualified_song(store, monkeypatch, title):
    calls, _ = setup(monkeypatch, payload=details(title=title, relations=[performance()]))
    assert not wikidata.probe({**TRACK, 'title': title}, store).genre_tags
    assert len(calls) == 1


@pytest.mark.parametrize('title', ['Song (Live)', 'Song [Cover]', 'Song - Live at Home', 'Song (Medley)',
                                  'Song (Partial)', 'Song [Excerpt]', 'Song - Excerpt'])
def test_matching_work_title_cannot_hide_a_named_version(store, monkeypatch, title):
    calls, _ = setup(monkeypatch, payload=details(title=title, relations=[performance(title=title)]))
    assert not wikidata.probe({**TRACK, 'title': title}, store).genre_tags
    assert len(calls) == 1


def test_live_in_the_song_name_is_not_a_version(store, monkeypatch):
    title = 'Live and Let Die'
    setup(monkeypatch, payload=details(title=title, relations=[performance(title=title)]))
    assert wikidata.probe({**TRACK, 'title': title}, store).genre_tags == ('rock music',)


@pytest.mark.parametrize('rows,outcome', [([], 'no_item'), ([binding(WORK, entity='Q2', genre=None)], 'no_genre'),
    ([binding(WORK, entity='Q2', genre='protest song')], 'unmapped'),
    ([binding(WORK, entity='Q2'), binding(WORK, entity='Q3')], 'ambiguous_or_incomplete')])
def test_work_outcomes_are_retained_without_inventing_a_genre(store, monkeypatch, rows, outcome):
    setup(monkeypatch, work=rows)
    result = wikidata.probe(TRACK, store)
    assert not any(wikidata.genres.match_tag(tag) for tag in result.genre_tags)
    lookup = next(o for o in result.observations if o.scope == 'work' and o.field == 'genre_lookup')
    assert lookup.value == {'outcome': outcome}


def test_normal_waterfall_persists_work_evidence_and_one_provider_vote(store, monkeypatch):
    setup(monkeypatch)
    tid, track = entry(store)
    assert waterfall.run_waterfall(store, [track], [{'name': 'wikidata', 'enabled': True}],
        lambda event: None, run_id='work-genre') == [tid]
    assert store.tracks.get_track_enrichment(tid)[0] == 'Rock'
    answers = store.enrichment_state.enrichment_provider_state(track['recording_id'])
    assert list(answers) == ['wikidata']
    assert answers['wikidata']['fields']['genre'] == 'Rock'
    rows = store.enrichment_state.metadata_observations(track['identity_key'])
    assert any(row['field'] == 'tags' and row['provenance']['scope'] == 'work'
               and row['provenance']['entity_id'] == 'Q2' for row in rows)


@pytest.mark.parametrize('saved', [False, True, 'missing_disambiguation'])
@pytest.mark.parametrize('disambiguation', ['partial recording, excerpt from a continuous mix',
                                          'excerpt from a continuous mix', 'PARTIAL recording'])
def test_partial_recording_disambiguation_cannot_borrow_whole_work_genre(
        store, monkeypatch, saved, disambiguation):
    payload = details(relations=[performance()], disambiguation=disambiguation)
    calls, read = setup(monkeypatch, payload=payload)
    tid, track = entry(store)
    before = store.tracks.get_track_enrichment(tid)[0]
    if saved:
        candidate = musicbrainz.work_candidate(RECORDING, payload)
        assert candidate['recording_disambiguation'] == disambiguation
        if saved == 'missing_disambiguation':
            candidate.pop('recording_disambiguation')
        with store.conn:
            assert recording_relationships.accept_supported_work(store.conn, track['recording_id'],
                {**candidate, 'matcher_version': musicbrainz.ALBUM_WORK_MATCHER_VERSION,
                 'support': {'title': 'Song', 'artist': 'Artist'}}, 1)
    assert waterfall.run_waterfall(store, [track], [{'name': 'wikidata', 'enabled': True}],
        lambda event: None, run_id='partial-work-review') == [tid]
    answer = store.enrichment_state.enrichment_provider_state(track['recording_id'])['wikidata']
    observed = {'provider_fields': answer['fields'],
                'selected_genre': store.tracks.get_track_enrichment(tid)[0],
                'requests': len(calls)}
    assert observed == {'provider_fields': {}, 'selected_genre': before, 'requests': 1}
    assert answer['status'] == 'no_match'
    if saved is True:
        read.assert_not_called()
    else:
        read.assert_called_once_with(RECORDING, store=store)


@pytest.mark.parametrize('saved', [False, True])
def test_dj_mix_membership_alone_does_not_imply_partial_recording(store, monkeypatch, saved):
    payload = details(relations=[performance()], disambiguation='part of “Essential Mix 2” DJ-mix')
    calls, read = setup(monkeypatch, payload=payload)
    tid, track = entry(store)
    if saved:
        candidate = musicbrainz.work_candidate(RECORDING, payload)
        with store.conn:
            assert recording_relationships.accept_supported_work(store.conn, track['recording_id'],
                {**candidate, 'matcher_version': musicbrainz.ALBUM_WORK_MATCHER_VERSION,
                 'support': {'title': 'Song', 'artist': 'Artist'}}, 1)
    assert waterfall.run_waterfall(store, [track], [{'name': 'wikidata', 'enabled': True}],
        lambda event: None, run_id='dj-mix-work') == [tid]
    assert store.tracks.get_track_enrichment(tid)[0] == 'Rock'
    assert len(calls) == 2
    if saved:
        read.assert_not_called()


@pytest.mark.parametrize('title', ['Song (Mixed)', 'Song [Mixed]', 'Song - Mixed', 'Song (MIXED)',
                                  'Song (Mixed) (Remastered 2009)'])
@pytest.mark.parametrize('qualified_recording_title', [False, True])
def test_mixed_track_uses_core_song_genre_without_changing_recording_identity(
        store, monkeypatch, title, qualified_recording_title):
    payload = details(title=title if qualified_recording_title else 'Song',
                      relations=[performance()], disambiguation='part of a DJ mix')
    setup(monkeypatch, payload=payload)
    tid, track = entry(store, title=title)
    assert not musicbrainz.matches_recording(details(), title, 'Artist')
    assert waterfall.run_waterfall(store, [track], [{'name': 'wikidata', 'enabled': True}],
        lambda event: None, run_id='mixed-song-genre') == [tid]
    assert store.tracks.get_track_enrichment(tid)[0] == 'Rock'
    answer = store.enrichment_state.enrichment_provider_state(track['recording_id'])['wikidata']
    assert answer['fields']['genre'] == 'Rock'


@pytest.mark.parametrize('title,attributes,artist', [
    ('Song (Mixed) (Named Remix)', [], 'Artist'),
    ('Song (Mixed)', ['partial'], 'Artist'),
    ('Song (Mixed)', ['live'], 'Artist'),
    ('Song (Mixed)', ['cover'], 'Artist'),
    ('Song (Mixed)', [], 'Another artist')])
def test_mixed_label_does_not_remove_other_work_safeguards(store, monkeypatch, title, attributes, artist):
    payload = details(relations=[performance(attributes=attributes)])
    setup(monkeypatch, payload=payload)
    assert not wikidata.probe({**TRACK, 'title': title, 'artist': artist}, store).genre_tags


def test_partial_recording_keeps_its_direct_recording_genre(store, monkeypatch):
    calls, read = setup(monkeypatch, direct=[binding()], payload=details(relations=[performance()],
        disambiguation='partial recording'))
    tid, track = entry(store)
    assert waterfall.run_waterfall(store, [track], [{'name': 'wikidata', 'enabled': True}],
        lambda event: None, run_id='partial-direct-genre') == [tid]
    assert store.tracks.get_track_enrichment(tid)[0] == 'Rock'
    assert len(calls) == 1
    read.assert_not_called()


def test_explicit_genre_correction_survives_a_work_suggestion(store, monkeypatch):
    setup(monkeypatch)
    tid, track = entry(store, genre='Ambient')
    assert waterfall.run_waterfall(store, [track], [{'name': 'wikidata', 'enabled': True}],
                                  lambda event: None) == [tid]
    assert store.tracks.get_track_enrichment(tid)[0] == 'Ambient'
    answer = store.enrichment_state.enrichment_provider_state(track['recording_id'])['wikidata']
    assert answer['fields']['genre'] == 'Rock'


def test_saved_accepted_work_reuses_its_evidence_without_fetching_musicbrainz(store, monkeypatch):
    calls, read = setup(monkeypatch)
    tid, track = entry(store)
    candidate = musicbrainz.work_candidate(RECORDING, details(relations=[performance()]))
    with store.conn:
        assert recording_relationships.accept_supported_work(store.conn, track['recording_id'],
            {**candidate, 'matcher_version': musicbrainz.ALBUM_WORK_MATCHER_VERSION,
             'support': {'title': 'Song', 'artist': 'Artist'}}, 1)
    assert wikidata.probe(track, store).genre_tags == ('rock music',)
    read.assert_not_called()
    assert len(calls) == 2


def test_withdrawn_work_cannot_be_silently_replaced(store, monkeypatch):
    calls, read = setup(monkeypatch)
    tid, track = entry(store)
    with store.conn:
        recording_relationships.link(store.conn, track['recording_id'], now=1,
            kind='performance_of', title='Song')
    # The public repository returns current detail; identify its relationship.
    row = store.conn.execute("SELECT id FROM recording_relationships WHERE recording_id=? AND kind='performance_of'",
                             (track['recording_id'],)).fetchone()
    with store.conn:
        recording_relationships.revise(store.conn, track['recording_id'], row['id'], 'unlink', now=2)
    assert not wikidata.probe(track, store).genre_tags
    read.assert_not_called()
    assert len(calls) == 1


def test_shared_musicbrainz_response_costs_one_request_for_both_providers(store, monkeypatch):
    calls = []
    payload = details(relations=[performance()])

    def fetch(request, **kwargs):
        calls.append(request.full_url)
        response = io.BytesIO(json.dumps(payload).encode())
        response.headers = {}
        return response

    iao = MusicBrainzIAO(open_fn=fetch, pacer=SimpleNamespace(wait=lambda: None))
    monkeypatch.setattr(musicbrainz, '_iao', iao)
    install(monkeypatch, lambda request, **kw: [binding(WORK, entity='Q2')]
            if 'wdt:P435' in parse_qs(urlsplit(request.full_url).query)['query'][0] else [])
    tid, track = entry(store)
    assert waterfall.run_waterfall(store, [track], [
        {'name': 'musicbrainz', 'enabled': True}, {'name': 'wikidata', 'enabled': True}],
        lambda event: None) == [tid]
    assert len(calls) == 1
    assert 'work-rels' in parse_qs(urlsplit(calls[0]).query)['inc'][0]
    assert store.tracks.get_track_enrichment(tid)[0] == 'Rock'


@pytest.mark.parametrize('relations', [[performance()], [], [performance(), performance(OTHER)]])
def test_musicbrainz_work_evidence_survives_restart_and_an_empty_process_cache(
        file_backed_store, monkeypatch, relations):
    store = file_backed_store
    requests = []
    payload = details(relations=relations)

    def fetch(request, **kwargs):
        requests.append(request.full_url)
        response = io.BytesIO(json.dumps(payload).encode())
        response.headers = {}
        return response

    monkeypatch.setattr(musicbrainz, '_iao', MusicBrainzIAO(open_fn=fetch,
        pacer=SimpleNamespace(wait=lambda: None)))
    tid, track = entry(store)
    assert waterfall.run_waterfall(store, [track], [{'name': 'musicbrainz', 'enabled': True}],
        lambda event: None, run_id='saved-musicbrainz') == [tid]
    assert len(requests) == 1
    saved = store.enrichment_state.source_observation(
        tid, 'musicbrainz', 'recording', RECORDING, 'work_relations')
    assert saved['relations'] == relations

    # A new application handle and a fresh IAO have no useful process cache.
    # Wikidata must use the durable answer, including no work or an ambiguity.
    unavailable = Mock(side_effect=AssertionError('MusicBrainz should not be requested again'))
    monkeypatch.setattr(musicbrainz, '_iao', MusicBrainzIAO(open_fn=unavailable,
        pacer=SimpleNamespace(wait=lambda: None)))
    install(monkeypatch, lambda request, **kw: [binding(WORK, entity='Q2')]
            if 'wdt:P435' in parse_qs(urlsplit(request.full_url).query)['query'][0] else [])
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        track = reopened.tracks.track_for_waterfall(tid)
        assert waterfall.run_waterfall(reopened, [track], [{'name': 'wikidata', 'enabled': True}],
            lambda event: None, run_id='after-restart') == [tid]
        genre = reopened.tracks.get_track_enrichment(tid)[0]
        assert (genre or None) == ('Rock' if len(relations) == 1 else None)
    unavailable.assert_not_called()


@pytest.mark.parametrize('relations', [[performance()], [], [performance(), performance(OTHER)]])
def test_wikidata_fallback_saves_musicbrainz_evidence_for_later_checks(file_backed_store, monkeypatch, relations):
    store = file_backed_store
    calls, read = setup(monkeypatch, payload=details(relations=relations))
    tid, track = entry(store, title='Song (Mixed)')
    assert waterfall.run_waterfall(store, [track], [{'name': 'wikidata', 'enabled': True}],
        lambda event: None, run_id='first-fallback') == [tid]
    assert read.call_count == 1
    assert set(store.enrichment_state.enrichment_provider_state(track['recording_id'])) == {'wikidata'}
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        result = wikidata.probe(reopened.tracks.track_for_waterfall(tid), reopened)
        assert result.genre_tags == (('rock music',) if len(relations) == 1 else ())
    assert read.call_count == 1


def test_failed_work_lookup_keeps_recording_evidence_pending_then_recovers(store, monkeypatch):
    calls, read = setup(monkeypatch)
    original = wikidata._iao.genres
    failure = [True]

    def lookup(kind, identity, **kwargs):
        if kind == 'work' and failure[0]:
            error = IntegrationUnavailable('wikidata', 'temporary', 1030, outage=False)
            net.record_probe_failure(error)
            raise error
        return original(kind, identity, **kwargs)

    monkeypatch.setattr(wikidata._iao, 'genres', lookup)
    tid, track = entry(store)
    run = lambda now: waterfall.run_waterfall(store, [track], [{'name': 'wikidata', 'enabled': True}],
        lambda event: None, now_fn=lambda: now)
    assert run(1000) == []
    answer = store.enrichment_state.enrichment_provider_state(track['recording_id'])['wikidata']
    assert answer['status'] == 'retry'
    rows = store.enrichment_state.metadata_observations(track['identity_key'])
    assert any(row['field'] == 'genre_lookup' and row['value'] == {'outcome': 'no_item'} for row in rows)
    failure[0] = False
    assert run(2000) == [tid]
    assert store.tracks.get_track_enrichment(tid)[0] == 'Rock'
    assert read.call_count == 1  # The successful MusicBrainz half survived the Wikidata failure.


@pytest.mark.parametrize('status', [404, 503])
def test_musicbrainz_absence_completes_but_an_outage_remains_retryable(store, monkeypatch, status):
    clock = [1000.0]
    failing = [True]

    def fetch(request, **kwargs):
        if failing[0]:
            raise urllib.error.HTTPError(request.full_url, status, 'unavailable', {'Retry-After': '60'}, None)
        response = io.BytesIO(json.dumps(details(relations=[performance()])).encode())
        response.headers = {}
        return response

    monkeypatch.setattr(musicbrainz, '_iao', MusicBrainzIAO(open_fn=fetch,
        now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0], pacer=SimpleNamespace(wait=lambda: None)))
    install(monkeypatch, lambda request, **kwargs: [binding(WORK, entity='Q2')]
            if 'wdt:P435' in parse_qs(urlsplit(request.full_url).query)['query'][0] else [], clock=clock)
    tid, track = entry(store)
    run = lambda: waterfall.run_waterfall(store, [track], [{'name': 'wikidata', 'enabled': True}],
                                         lambda event: None, now_fn=lambda: clock[0])
    assert run() == ([tid] if status == 404 else [])
    answer = store.enrichment_state.enrichment_provider_state(track['recording_id'])['wikidata']
    observations = store.enrichment_state.metadata_observations(track['identity_key'])
    assert any(row['field'] == 'genre_lookup' and row['value'] == {'outcome': 'no_item'} for row in observations)
    if status == 404:
        assert answer['status'] == 'no_match'
        assert not store.enrichment_state.integration_cooldown('musicbrainz')
    else:
        assert answer['status'] == 'retry'
        cooldown = store.enrichment_state.integration_cooldown('musicbrainz')
        assert cooldown['retry_at'] > clock[0]
        clock[0] = max(cooldown['retry_at'], answer['retry_at']) + 1
        failing[0] = False
        assert run() == [tid]
        assert store.tracks.get_track_enrichment(tid)[0] == 'Rock'


@pytest.mark.parametrize('previous_scope', [None, 'recording_then_verified_whole_work', 'before_mixed'])
def test_changed_wikidata_policy_rechecks_only_wikidata(store, monkeypatch, previous_scope):
    import hashlib
    from tests.test_provider_coverage import Provider, config, worker
    from yt_playlist.util import genre_catalog

    calls, _ = setup(monkeypatch)
    tid, track = entry(store, title='Song (Mixed)')
    probe = Mock(wraps=wikidata.probe)
    monkeypatch.setattr(wikidata, 'probe', probe)
    brainz = Provider('musicbrainz')
    config(store, {'musicbrainz', 'wikidata'})
    run = worker(store, [brainz, wikidata])
    assert run.drain_once() > 0
    assert brainz.calls == [tid]
    assert probe.call_count == 1
    assert len(calls) == 2  # One direct lookup and one work lookup.
    answers = store.enrichment_state.enrichment_provider_state(track['recording_id'], include_previous=True)
    assert answers['musicbrainz']['fields']['genre'] == 'house'
    assert answers['wikidata']['fields']['genre'] == 'Rock'
    # The same drain legitimately visits the resulting disagreement as well.
    assert store.enrichment.repository.open_conflict_subjects() == [
        {'entry_id': tid, 'recording_id': track['recording_id'], 'field': 'genre'}]
    assert run.drain_once() == 0
    old = {'version': 1, 'key': '', 'genres': {'catalog': genre_catalog.REVISION,
        'policy': enrichment.GENRE_POLICY_VERSION, 'enabled': store.genres.get_genre_whitelist()}}
    if previous_scope is not None:
        old['genres']['scope'] = 'recording_then_verified_whole_work'
    if previous_scope == 'before_mixed':
        old['genres']['version_evidence'] = 'attributes_title_and_recording_disambiguation'
    with store.conn:
        store.conn.execute("UPDATE enrichment_provider_config SET fingerprint=? WHERE provider='wikidata'",
                           (hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest(),))
    assert run.drain_once() > 0
    assert brainz.calls == [tid]
    assert probe.call_count == 2  # Only Wikidata repeats its provider probe.
    assert len(calls) == 2  # Both probes reuse the same cached provider responses.
    answer = store.enrichment_state.enrichment_provider_state(track['recording_id'], include_previous=True)['wikidata']
    assert answer['fields']['genre'] == 'Rock'
    assert run.drain_once() == 0
