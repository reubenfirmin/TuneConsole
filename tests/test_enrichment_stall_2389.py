"""Focused regression tests for #2389: enrichment stall recovery and First checks readout."""
import io
import json
import logging
import urllib.error
from functools import partial
from types import SimpleNamespace

import pytest

from yt_playlist.enrich.enrich_worker import EnrichWorker
from yt_playlist.integrations import discogs as discogs_access, lastfm as lastfm_access
from yt_playlist.integrations.base import CredentialedAccessState, IntegrationUnavailable
from yt_playlist.integrations.musicbrainz import MusicBrainzIAO
from yt_playlist.providers import (
    acousticbrainz, discogs, enrichment, lastfm, musicbrainz, wikidata,
)
from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.providers.enrichment_attempts import SUSTAINED_OUTAGE_FAILURES
from yt_playlist.providers.waterfall import run_waterfall


def _http_error(url, code, headers=None):
    with urllib.error.HTTPError(url, code, 'controlled error', headers or {}, None) as err:
        return err


def _worker(store, clock, providers):
    ctx = SimpleNamespace(
        store=store,
        now_fn=lambda: clock[0],
        logger=logging.getLogger(__name__),
        rec_worker=SimpleNamespace(trigger_content_update=lambda keys: None),
    )
    return EnrichWorker(
        ctx,
        waterfall_fn=partial(run_waterfall, registry={p.name: p for p in providers}),
    )


def _healthy_provider(name, *, genre='House', year='1999'):
    calls = []

    def probe(track, store):
        calls.append(track['id'])
        fields = {}
        if genre:
            fields['genre'] = genre
        if year:
            fields['year'] = year
        return EnrichmentResult(name, fields)

    return SimpleNamespace(
        name=name,
        calls=calls,
        available=lambda store: True,
        tripped=lambda: False,
        probe=probe,
    )


def test_lastfm_403_persists_auth_cooldown_unblocks_completions_and_recovers_on_new_key(
        store, monkeypatch, canonical_genre_matcher):
    monkeypatch.delenv('LASTFM_API_KEY', raising=False)
    clock = [1000.0]
    lastfm_calls = []

    def open_lastfm(request, *, timeout):
        lastfm_calls.append(request.full_url)
        if 'api_key=bad-key' in request.full_url:
            raise _http_error(request.full_url, 403)
        import urllib.parse
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        payload = {'track': {'name': params['track'][0], 'artist': {'name': params['artist'][0]},
                             'toptags': {'tag': [{'name': 'house'}]}}}
        return io.BytesIO(json.dumps(payload).encode())

    iao = lastfm_access.LastFmIAO(
        now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0],
        open_fn=open_lastfm, pacer=SimpleNamespace(wait=lambda: None),
    )
    monkeypatch.setattr(lastfm, '_iao', iao)
    store.settings.set_setting('lastfm_api_key', 'bad-key')
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('lastfm', 'deezer')}
        for p in enrichment.PROVIDERS
    ])
    t1 = store.tracks.upsert_track('v1', 'Song One', 'Artist', None, 200, created_at=11)
    t2 = store.tracks.upsert_track('v2', 'Song Two', 'Artist', None, 200, created_at=10)
    r1 = store.tracks.catalog_subject(t1)['recording_id']
    r2 = store.tracks.catalog_subject(t2)['recording_id']
    # Seed an open genre conflict on t1; missing Last.fm must not retire it prematurely.
    store.enrichment.upsert_conflict(
        t1, 'genre',
        [{'provider': 'deezer', 'value': 'House'}, {'provider': 'lastfm', 'value': 'Rock'}],
        now=900.0,
    )
    deezer = _healthy_provider('deezer', genre='House', year='1999')
    w = _worker(store, clock, [lastfm, deezer])

    # Both tracks complete Deezer and record whole-recording completion despite Last.fm 403.
    # (Returns 3 = 2 enriched tracks + 1 open conflict pass on t1.)
    assert w.drain_once(limit=2) == 3
    assert len(lastfm_calls) == 1  # Second track skipped via persisted lastfm:auth cooldown.
    assert deezer.calls == [t1, t2]
    assert store.enrichment_state.integration_cooldown('lastfm') is None
    auth_cd = store.enrichment_state.integration_cooldown('lastfm:auth')
    assert auth_cd is not None and auth_cd['retry_at'] == 1030.0
    assert iao.availability('api').ready(clock[0])

    # Whole-recording run history advanced for both tracks, while lastfm stays queued=1.
    hist_r1 = store.conn.execute(
        'SELECT run_id,completed_at,is_refresh FROM recording_enrichment_runs WHERE recording_id=? ORDER BY position',
        (r1,)).fetchall()
    hist_r2 = store.conn.execute(
        'SELECT run_id,completed_at,is_refresh FROM recording_enrichment_runs WHERE recording_id=? ORDER BY position',
        (r2,)).fetchall()
    assert len(hist_r1) == 1 and len(hist_r2) == 1
    assert store.enrichment_state.enrichment_provider_jobs(r1) == ['lastfm']
    assert store.enrichment_state.enrichment_provider_jobs(r2) == ['lastfm']
    # Track 2 never got a bogus lastfm:retry row; only Track 1 probed before auth cooldown persisted.
    row_r2 = store.conn.execute(
        "SELECT status, queued FROM enrichment_provider_state WHERE recording_id=? AND provider='lastfm'",
        (r2,)).fetchone()
    assert tuple(row_r2) == ('queued', 1)
    # Conflict stays open while lastfm has not answered.
    assert store.enrichment_reports.outstanding_conflicts() == 1

    # Persisted auth cooldown survives a recreated IAO and prevents queue thrashing.
    recreated = lastfm_access.LastFmIAO(
        now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0],
        open_fn=lambda *a, **kw: pytest.fail('Persisted lastfm:auth cooldown was bypassed'),
        pacer=SimpleNamespace(wait=lambda: None),
    )
    with recreated.context(CredentialedAccessState.for_store(store, lambda: lastfm.api_key(store))):
        with pytest.raises(IntegrationUnavailable) as deferred:
            recreated.get({'method': 'artist.gettoptags', 'artist': 'Artist'})
        assert deferred.value.deferred is True and deferred.value.retry_at == 1030.0
    assert w.drain_once(limit=2) == 0

    # Once auth cooldown expires and Last.fm still 403s, re-probing does NOT stamp duplicate run history.
    clock[0] = 1031.0
    w.drain_once(limit=2)
    assert len(lastfm_calls) == 2
    assert store.conn.execute(
        'SELECT run_id,completed_at,is_refresh FROM recording_enrichment_runs WHERE recording_id=? ORDER BY position',
        (r1,)).fetchall() == hist_r1
    assert store.conn.execute(
        'SELECT run_id,completed_at,is_refresh FROM recording_enrichment_runs WHERE recording_id=? ORDER BY position',
        (r2,)).fetchall() == hist_r2
    assert w.drain_once(limit=2) == 0

    # Replacing the key clears lastfm:auth immediately and backfills only Last.fm (no extra Deezer calls).
    store.settings.set_setting('lastfm_api_key', 'good-key')
    clock[0] = 1032.0
    assert w.drain_once(limit=2) == 2
    assert store.enrichment_state.integration_cooldown('lastfm:auth') is None
    assert deezer.calls == [t1, t2]  # Healthy provider reused without repeating HTTP.
    assert store.enrichment_state.enrichment_provider_jobs(r1) == []
    assert store.enrichment_state.enrichment_provider_jobs(r2) == []
    assert store.enrichment_reports.outstanding_conflicts() == 0


def test_discogs_403_persists_auth_cooldown_across_restarts_without_blocking_public_reads(
        store, monkeypatch):
    monkeypatch.delenv('DISCOGS_TOKEN', raising=False)
    clock = [1000.0]
    calls = []

    def open_discogs(request, *, timeout):
        calls.append(request.full_url)
        if 'token=bad-token' in request.full_url:
            raise _http_error(request.full_url, 403)
        if '/releases/' in request.full_url:
            return io.BytesIO(json.dumps({'id': 123, 'title': 'Single', 'artists': [{'name': 'Artist'}]}).encode())
        return io.BytesIO(json.dumps({'results': [{'id': 123, 'title': 'Artist - Song'}]}).encode())

    iao = discogs_access.DiscogsIAO(
        now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0],
        open_fn=open_discogs, pacer=SimpleNamespace(wait=lambda *a: None),
    )
    monkeypatch.setattr(discogs, '_iao', iao)
    store.settings.set_setting('discogs_token', 'bad-token')
    with pytest.raises(IntegrationUnavailable):
        discogs.search_releases('Song', store=store)
    assert store.enrichment_state.integration_cooldown('discogs') is None
    assert store.enrichment_state.integration_cooldown('discogs:auth') is not None

    # Recreated IAO honors persisted discogs:auth for search, allows public release reads,
    # and admits a replacement token immediately.
    recreated = discogs_access.DiscogsIAO(
        now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0],
        open_fn=open_discogs, pacer=SimpleNamespace(wait=lambda *a: None),
    )
    monkeypatch.setattr(discogs, '_iao', recreated)
    with pytest.raises(IntegrationUnavailable):
        discogs.search_releases('Other', store=store)
    assert len(calls) == 1
    assert discogs.release_details(123, store=store)['id'] == 123
    assert 'token=' not in calls[-1]
    store.settings.set_setting('discogs_token', 'good-token')
    assert len(discogs.search_releases('Other', store=store)) == 1
    assert store.enrichment_state.integration_cooldown('discogs:auth') is None


def test_acousticbrainz_self_heals_without_mbid_and_skips_during_musicbrainz_cooldown(
        store, monkeypatch):
    clock = [1000.0]
    mb_calls = []

    def open_mb(request, *, timeout):
        mb_calls.append(request.full_url)
        return io.BytesIO(b'{"recordings": []}')

    monkeypatch.setattr(musicbrainz, '_iao', MusicBrainzIAO(
        now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0],
        open_fn=open_mb, pacer=SimpleNamespace(wait=lambda: None),
    ))
    monkeypatch.setattr(acousticbrainz, 'probe', lambda *a, **kw: pytest.fail('AcousticBrainz should not run without MBID'))
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('musicbrainz', 'acousticbrainz')}
        for p in enrichment.PROVIDERS
    ])
    t1 = store.tracks.upsert_track('v1', 'Unknown Song', 'Unknown Artist', None, 200, created_at=10)
    r1 = store.tracks.catalog_subject(t1)['recording_id']
    # Simulate an existing track from the live DB: musicbrainz already returned no_match,
    # while acousticbrainz is stuck in status='retry', queued=1.
    store.enrichment_state.record_enrichment_attempt(
        'unknown song|unknown artist', 'musicbrainz', {}, retry=False, now=900.0, video_id='v1')
    store.enrichment_state.record_enrichment_attempt(
        'unknown song|unknown artist', 'acousticbrainz', {}, retry=True, now=900.0, video_id='v1',
        error='MusicBrainz HTTP 503')
    store.enrichment_state.repository.queue_provider_jobs(r1, ['acousticbrainz'])
    # Even while MusicBrainz is in cooldown, t1 self-heals acousticbrainz without calling MB.
    store.enrichment_state.defer_integration('musicbrainz', now=1000.0, retry_after=1500.0,
                                             error='MusicBrainz HTTP 503')
    w = _worker(store, clock, [musicbrainz, acousticbrainz])
    assert w.drain_once(limit=2) == 1
    assert mb_calls == []
    ab_state = store.enrichment_state.enrichment_provider_state(r1, include_previous=True)['acousticbrainz']
    assert ab_state['status'] == 'no_match' and ab_state['queued'] == 0

    # A brand-new track while MusicBrainz is in cooldown does NOT get picked or stamped acousticbrainz:retry.
    t2 = store.tracks.upsert_track('v2', 'Another Song', 'Artist', None, 200, created_at=11)
    r2 = store.tracks.catalog_subject(t2)['recording_id']
    assert w.drain_once(limit=2) == 0
    assert store.enrichment_state.enrichment_provider_state(r2) == {}


def test_wikidata_defers_during_musicbrainz_cooldown_without_wasting_sparql_calls(
        store, monkeypatch):
    clock = [1000.0]
    wd_calls = []

    def fake_wikidata_probe(track, store=None):
        wd_calls.append(track['id'])
        return EnrichmentResult('wikidata', {})

    monkeypatch.setattr(wikidata, 'probe', fake_wikidata_probe)
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('musicbrainz', 'wikidata', 'deezer')}
        for p in enrichment.PROVIDERS
    ])
    t1 = store.tracks.upsert_track('v1', 'Song', 'Artist', None, 200, created_at=10)
    r1 = store.tracks.catalog_subject(t1)['recording_id']
    store.enrichment.apply_provider_fields(
        t1, 'musicbrainz', {'mb_recording_id': '11111111-1111-1111-1111-111111111111'},
        providers=('musicbrainz',))
    # Sustained MusicBrainz outage (failures >= SUSTAINED_OUTAGE_FAILURES).
    for _ in range(SUSTAINED_OUTAGE_FAILURES):
        store.enrichment_state.defer_integration(
            'musicbrainz', now=clock[0], retry_after=clock[0] + 300.0, error='MusicBrainz HTTP 503')

    deezer = _healthy_provider('deezer')
    w = _worker(store, clock, [musicbrainz, wikidata, deezer])
    assert w.drain_once(limit=2) == 1
    assert wd_calls == []  # Wikidata did NOT burn a SPARQL call while MB is in cooldown.
    assert deezer.calls == [t1]
    # Whole-recording completion still recorded under sustained outage, with MB and Wikidata queued.
    hist = store.conn.execute(
        'SELECT run_id,completed_at,is_refresh FROM recording_enrichment_runs WHERE recording_id=? ORDER BY position',
        (r1,)).fetchall()
    assert len(hist) == 1
    assert set(store.enrichment_state.enrichment_provider_jobs(r1)) == {'musicbrainz', 'wikidata'}
    # No bogus wikidata:retry row was written.
    wd_row = store.conn.execute(
        "SELECT status, queued FROM enrichment_provider_state WHERE recording_id=? AND provider='wikidata'",
        (r1,)).fetchone()
    assert tuple(wd_row) == ('queued', 1)

    # Once MusicBrainz cooldown expires, SQL admits the track for MB + Wikidata backfill without re-running Deezer.
    clock[0] = 2000.0
    mb = _healthy_provider('musicbrainz', genre='', year='1999')
    w2 = _worker(store, clock, [mb, wikidata, deezer])
    assert w2.drain_once(limit=2) == 1
    assert mb.calls == [t1]
    assert wd_calls == [t1]
    assert deezer.calls == [t1]
    assert store.enrichment_state.enrichment_provider_jobs(r1) == []


def test_transient_outage_below_threshold_still_holds_whole_recording_completion(store):
    clock = [1000.0]
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('musicbrainz', 'deezer')}
        for p in enrichment.PROVIDERS
    ])
    t1 = store.tracks.upsert_track('v1', 'Song', 'Artist', None, 200, created_at=10)
    r1 = store.tracks.catalog_subject(t1)['recording_id']
    # Single transient outage (failures == 1 < SUSTAINED_OUTAGE_FAILURES).
    store.enrichment_state.defer_integration(
        'musicbrainz', now=clock[0], retry_after=clock[0] + 60.0, error='MusicBrainz HTTP 503')
    deezer = _healthy_provider('deezer')
    w = _worker(store, clock, [musicbrainz, deezer])
    assert w.drain_once(limit=2) == 0
    assert deezer.calls == [t1]
    assert store.conn.execute(
        'SELECT count(*) FROM recording_enrichment_runs WHERE recording_id=?', (r1,)).fetchone()[0] == 0


def test_wikidata_with_mb_tags_only_does_not_spin_during_musicbrainz_cooldown(store, monkeypatch):
    clock = [1000.0]
    wd_calls = []
    monkeypatch.setattr(wikidata, 'probe', lambda t, store=None: (wd_calls.append(t['id']), EnrichmentResult('wikidata', {}))[1])
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('musicbrainz', 'wikidata')}
        for p in enrichment.PROVIDERS
    ])
    mbid = '22222222-2222-2222-2222-222222222222'
    t1 = store.tracks.upsert_track('v1', 'Tag Only Song', 'Artist', None, 200, created_at=10)
    r1 = store.tracks.catalog_subject(t1)['recording_id']
    store.enrichment.apply_provider_fields(
        t1, 'musicbrainz', {'mb_recording_id': mbid}, providers=('musicbrainz',))
    # Seed a MusicBrainz recording native source with tags only (no work_relations) plus a
    # performance_of relationship lacking recording_disambiguation.
    from yt_playlist.providers.base import MetadataObservation
    from yt_playlist.repos import recording_relationships
    store.enrichment_state.record_metadata_observations(
        t1, 'musicbrainz',
        [MetadataObservation('tags', [{'name': 'rock', 'count': 5}], 'recording', mbid, 'reported')],
        run_id='test-run-1', now=900.0,
    )
    with store.conn:
        recording_relationships.link(store.conn, r1, now=900.0, kind='performance_of', title='Tag Only Song')
    store.enrichment_queue.mark_recordings_enriched([r1], now=900.0)
    store.enrichment_state.record_enrichment_attempt(
        'tag only song|artist', 'musicbrainz', {'mb_recording_id': mbid}, retry=False, now=900.0, video_id='v1')
    store.enrichment_state.repository.queue_provider_jobs(r1, ['wikidata'])
    store.enrichment_state.defer_integration(
        'musicbrainz', now=clock[0], retry_after=clock[0] + 300.0, error='MusicBrainz HTTP 503')

    # SQL must NOT admit the track solely for wikidata during an active MusicBrainz cooldown.
    assert store.enrichment_queue.next_enrich_batch(limit=5, providers=['musicbrainz', 'wikidata'], now=clock[0]) == []
    w = _worker(store, clock, [musicbrainz, wikidata])
    assert w.drain_once(limit=5) == 0
    assert wd_calls == []


def test_mid_batch_external_musicbrainz_cooldown_applies_to_next_track(store, monkeypatch):
    clock = [1000.0]
    wd_calls, mb_calls = [], []
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('musicbrainz', 'wikidata', 'deezer')}
        for p in enrichment.PROVIDERS
    ])
    t1 = store.tracks.upsert_track('v1', 'First Song', 'Artist', None, 200, created_at=12)
    t2 = store.tracks.upsert_track('v2', 'Second Song', 'Artist', None, 200, created_at=11)
    t3 = store.tracks.upsert_track('v3', 'Third Song', 'Artist', None, 200, created_at=10)
    r2 = store.tracks.catalog_subject(t2)['recording_id']
    r3 = store.tracks.catalog_subject(t3)['recording_id']
    mbid2 = '44444444-4444-4444-4444-444444444444'
    store.enrichment.apply_provider_fields(
        t2, 'musicbrainz', {'mb_recording_id': mbid2}, providers=('musicbrainz',))
    # Track 2 already completed MusicBrainz (so MB is reused) and only needs Wikidata.
    store.enrichment_state.record_enrichment_attempt(
        'second song|artist', 'musicbrainz', {'mb_recording_id': mbid2}, retry=False, now=900.0, video_id='v2')
    store.enrichment_state.repository.queue_provider_jobs(r2, ['wikidata'])

    def deezer_probe(track, store):
        if track['id'] == t1:
            # Simulate an external worker (e.g. catalog grooming) persisting MB 503 cooldown mid-batch.
            store.enrichment_state.defer_integration(
                'musicbrainz', now=clock[0], retry_after=clock[0] + 300.0, error='MusicBrainz HTTP 503')
        return EnrichmentResult('deezer', {'genre': 'House'})

    deezer = SimpleNamespace(
        name='deezer', available=lambda s: True, tripped=lambda: False, probe=deezer_probe)
    mb = SimpleNamespace(
        name='musicbrainz', available=lambda s: True, tripped=lambda: False,
        probe=lambda t, s: (mb_calls.append(t['id']), EnrichmentResult('musicbrainz', {}))[1])
    monkeypatch.setattr(
        wikidata, 'probe',
        lambda t, s=None: (wd_calls.append(t['id']), EnrichmentResult('wikidata', {}))[1])

    w = _worker(store, clock, [mb, wikidata, deezer])
    w.drain_once(limit=5)
    # Track 1 ran before the external cooldown; tracks 2 and 3 observed the fresh SQLite cooldown.
    assert mb_calls == [t1]
    assert wd_calls == []
    # Neither Track 2 (wikidata) nor Track 3 (musicbrainz) received a bogus retry row.
    wd_r2 = store.conn.execute(
        "SELECT status FROM enrichment_provider_state WHERE recording_id=? AND provider='wikidata'",
        (r2,)).fetchone()
    mb_r3 = store.conn.execute(
        "SELECT status FROM enrichment_provider_state WHERE recording_id=? AND provider='musicbrainz'",
        (r3,)).fetchone()
    assert wd_r2 is None or wd_r2['status'] != 'retry'
    assert mb_r3 is None or mb_r3['status'] != 'retry'


def test_resweep_does_not_spin_on_acousticbrainz_with_older_cycle_mb_no_match(store):
    clock = [1000.0]
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('musicbrainz', 'acousticbrainz', 'deezer')}
        for p in enrichment.PROVIDERS
    ])
    t1 = store.tracks.upsert_track('v1', 'Old Cycle Song', 'Artist', None, 200, created_at=10)
    r1 = store.tracks.catalog_subject(t1)['recording_id']
    # Seed: first_enriched_at=100, last_enriched_at=500; musicbrainz no_match in cycle=100;
    # deezer completed in cycle=500; acousticbrainz pending; active MB cooldown.
    store.enrichment_queue.mark_recordings_enriched([r1], now=100.0)
    store.enrichment_state.record_enrichment_attempt(
        'old cycle song|artist', 'musicbrainz', {}, retry=False, now=100.0, video_id='v1')
    store.enrichment_queue.mark_recordings_enriched([r1], now=500.0)
    store.enrichment_state.record_enrichment_attempt(
        'old cycle song|artist', 'deezer', {'genre': ''}, retry=False, now=500.0, video_id='v1')
    store.enrichment_state.defer_integration(
        'musicbrainz', now=clock[0], retry_after=clock[0] + 300.0, error='MusicBrainz HTTP 503')

    # Resweep (non-coverage pass) must NOT admit t1 while MusicBrainz is in cooldown.
    batch = store.enrichment_queue.resweep_batch(
        stale_before=900.0, limit=5, providers=['musicbrainz', 'acousticbrainz', 'deezer'], now=clock[0])
    assert batch == []


def test_resweep_advances_stale_recording_with_degraded_queued_provider_and_catches_up_on_recovery(
        store, monkeypatch):
    monkeypatch.delenv('LASTFM_API_KEY', raising=False)
    clock = [1000.0]
    lastfm_calls = []

    def open_lastfm(request, *, timeout):
        lastfm_calls.append(request.full_url)
        if 'api_key=bad-key' in request.full_url:
            raise _http_error(request.full_url, 403)
        payload = {'track': {'name': 'Song', 'artist': {'name': 'Artist'},
                             'toptags': {'tag': [{'name': 'rock'}]}}}
        return io.BytesIO(json.dumps(payload).encode())

    iao = lastfm_access.LastFmIAO(
        now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0],
        open_fn=open_lastfm, pacer=SimpleNamespace(wait=lambda: None),
    )
    monkeypatch.setattr(lastfm, '_iao', iao)
    store.settings.set_setting('lastfm_api_key', 'bad-key')
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('lastfm', 'deezer')}
        for p in enrichment.PROVIDERS
    ])
    t1 = store.tracks.upsert_track('v1', 'Song', 'Artist', None, 200, created_at=10)
    r1 = store.tracks.catalog_subject(t1)['recording_id']
    # Leave bpm NULL so recording remains eligible for resweep.
    deezer = _healthy_provider('deezer', genre='House', year='1999')
    w = _worker(store, clock, [lastfm, deezer])

    # Initial pass completes under degraded lastfm:auth; lastfm stays queued=1.
    assert w.drain_once(limit=5) == 1
    assert store.enrichment_state.enrichment_provider_jobs(r1) == ['lastfm']

    # 35 days later, cooldown expired so primary probes lastfm once, hits 403 to re-arm auth cooldown;
    # the next turn (within cooldown) unblocks resweep and stamps a refresh completion.
    clock[0] += 35 * 86400
    assert w.drain_once(limit=5) == 0
    clock[0] += 1.0
    assert w.drain_once(limit=5) == 1
    hist = store.conn.execute(
        'SELECT completed_at, is_refresh FROM recording_enrichment_runs WHERE recording_id=? ORDER BY position',
        (r1,)).fetchall()
    assert [(row['completed_at'], row['is_refresh']) for row in hist] == [(1000.0, 0), (clock[0], 1)]
    assert store.enrichment_state.enrichment_provider_jobs(r1) == ['lastfm']
    # Does not loop immediately on the same tick.
    assert w.drain_once(limit=5) == 0

    # Once valid key is configured, primary queue drains queued lastfm job and clears queued=0.
    store.settings.set_setting('lastfm_api_key', 'good-key')
    clock[0] += 60.0
    assert w.drain_once(limit=5) == 1
    assert store.enrichment_state.enrichment_provider_jobs(r1) == []
    assert any('api_key=good-key' in u for u in lastfm_calls)


def test_resweep_unstucks_stale_recording_with_completed_healthy_providers_in_cycle(store, monkeypatch):
    monkeypatch.delenv('LASTFM_API_KEY', raising=False)
    clock = [500.0 + 35 * 86400]
    monkeypatch.setattr(lastfm, 'probe', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('should skip auth cooldown')))
    store.settings.set_setting('lastfm_api_key', 'bad-key')
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('lastfm', 'deezer')}
        for p in enrichment.PROVIDERS
    ])
    t1 = store.tracks.upsert_track('v1', 'Stranded Refresh', 'Artist', None, 200, created_at=10)
    r1 = store.tracks.catalog_subject(t1)['recording_id']
    store.enrichment_queue.mark_recordings_enriched([r1], now=500.0)
    # Healthy provider already finished in cycle=500 with queued=0, while lastfm remained queued=1.
    store.enrichment_state.record_enrichment_attempt(
        'stranded refresh|artist', 'deezer', {'genre': 'House'}, retry=False, now=500.0, video_id='v1',
        providers=('lastfm', 'deezer'))
    store.enrichment_state.repository.queue_provider_jobs(r1, ['lastfm'])
    deezer = _healthy_provider('deezer', genre='House', year='1999')
    w = _worker(store, clock, [lastfm, deezer])
    w.commands.state.reconcile_provider_configuration(w.commands.configuration({'lastfm': lastfm, 'deezer': deezer}))
    tag = __import__('hashlib').sha256(b'bad-key').hexdigest()[:16]
    store.enrichment_state.defer_integration(
        'lastfm:auth', now=clock[0], retry_after=clock[0] + 60.0, error=f'{tag}|Last.fm HTTP 403')

    assert w.drain_once(limit=5) == 1
    hist = store.conn.execute(
        'SELECT completed_at, is_refresh FROM recording_enrichment_runs WHERE recording_id=? ORDER BY position',
        (r1,)).fetchall()
    assert [(row['completed_at'], row['is_refresh']) for row in hist] == [(500.0, 0), (clock[0], 1)]
    assert deezer.calls == []  # Reused completed current-cycle Deezer evidence cleanly.
    assert store.enrichment_state.enrichment_provider_jobs(r1) == ['lastfm']
    assert w.drain_once(limit=5) == 0


def test_first_pass_stranded_recording_completes_when_only_degraded_provider_remains(store, monkeypatch):
    monkeypatch.delenv('LASTFM_API_KEY', raising=False)
    clock = [1000.0]
    store.settings.set_setting('lastfm_api_key', 'bad-key')
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('lastfm', 'deezer')}
        for p in enrichment.PROVIDERS
    ])
    t1 = store.tracks.upsert_track('v1', 'Stranded First', 'Artist', None, 200, created_at=10)
    r1 = store.tracks.catalog_subject(t1)['recording_id']
    # First pass: deezer already ran (cycle=-1, queued=0), lastfm queued=1, first_enriched_at still NULL.
    store.enrichment_state.record_enrichment_attempt(
        'stranded first|artist', 'deezer', {'genre': 'House'}, retry=False, now=950.0, video_id='v1',
        providers=('lastfm', 'deezer'))
    store.enrichment_state.repository.queue_provider_jobs(r1, ['lastfm'])
    deezer = _healthy_provider('deezer', genre='House', year='1999')
    w = _worker(store, clock, [lastfm, deezer])
    w.commands.state.reconcile_provider_configuration(w.commands.configuration({'lastfm': lastfm, 'deezer': deezer}))
    tag = __import__('hashlib').sha256(b'bad-key').hexdigest()[:16]
    store.enrichment_state.defer_integration(
        'lastfm:auth', now=clock[0], retry_after=clock[0] + 60.0, error=f'{tag}|Last.fm HTTP 403')

    assert w.drain_once(limit=5) == 1
    hist = store.conn.execute(
        'SELECT completed_at, is_refresh FROM recording_enrichment_runs WHERE recording_id=? ORDER BY position',
        (r1,)).fetchall()
    assert [(row['completed_at'], row['is_refresh']) for row in hist] == [(1000.0, 0)]
    assert w.drain_once(limit=5) == 0


def test_resweep_does_not_bypass_transient_single_failure_cooldown(store):
    clock = [500.0 + 35 * 86400]
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('musicbrainz', 'deezer')}
        for p in enrichment.PROVIDERS
    ])
    t1 = store.tracks.upsert_track('v1', 'Transient Pause', 'Artist', None, 200, created_at=10)
    r1 = store.tracks.catalog_subject(t1)['recording_id']
    store.enrichment_queue.mark_recordings_enriched([r1], now=500.0)
    store.enrichment_state.record_enrichment_attempt(
        'transient pause|artist', 'deezer', {'genre': 'House'}, retry=False, now=500.0, video_id='v1',
        providers=('musicbrainz', 'deezer'))
    store.enrichment_state.defer_integration(
        'musicbrainz', now=clock[0], retry_after=clock[0] + 60.0, error='MusicBrainz HTTP 503')
    assert store.enrichment_queue.resweep_batch(
        stale_before=clock[0] - 30 * 86400, limit=5, providers=['musicbrainz', 'deezer'], now=clock[0]) == []


def test_resweep_advances_under_sustained_musicbrainz_outage_with_wikidata_pending(store, monkeypatch):
    clock = [500.0 + 35 * 86400]
    wd_calls = []
    monkeypatch.setattr(wikidata, 'probe', lambda t, store=None: (wd_calls.append(t['id']), EnrichmentResult('wikidata', {}))[1])
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('musicbrainz', 'wikidata', 'deezer')}
        for p in enrichment.PROVIDERS
    ])
    mbid = '55555555-5555-5555-5555-555555555555'
    t1 = store.tracks.upsert_track('v1', 'MB Outage Stale', 'Artist', None, 200, created_at=10)
    r1 = store.tracks.catalog_subject(t1)['recording_id']
    store.enrichment.apply_provider_fields(t1, 'musicbrainz', {'mb_recording_id': mbid}, providers=('musicbrainz',))
    store.enrichment_queue.mark_recordings_enriched([r1], now=500.0)
    store.enrichment_state.record_enrichment_attempt(
        'mb outage stale|artist', 'deezer', {'genre': 'House'}, retry=False, now=500.0, video_id='v1',
        providers=('musicbrainz', 'wikidata', 'deezer'))
    store.enrichment_state.record_enrichment_attempt(
        'mb outage stale|artist', 'musicbrainz', {'mb_recording_id': mbid}, retry=False, now=500.0, video_id='v1',
        providers=('musicbrainz', 'wikidata', 'deezer'))
    store.enrichment_state.repository.queue_provider_jobs(r1, ['wikidata'])
    for _ in range(SUSTAINED_OUTAGE_FAILURES):
        store.enrichment_state.defer_integration(
            'musicbrainz', now=clock[0], retry_after=clock[0] + 300.0, error='MusicBrainz HTTP 503')

    deezer = _healthy_provider('deezer')
    w = _worker(store, clock, [musicbrainz, wikidata, deezer])
    assert w.drain_once(limit=5) == 1
    assert wd_calls == []
    hist = store.conn.execute(
        'SELECT completed_at, is_refresh FROM recording_enrichment_runs WHERE recording_id=? ORDER BY position',
        (r1,)).fetchall()
    assert [(row['completed_at'], row['is_refresh']) for row in hist] == [(500.0, 0), (clock[0], 1)]
    assert w.drain_once(limit=5) == 0


def test_priority_enrichment_does_not_loop_while_provider_is_degraded(store, monkeypatch):
    monkeypatch.delenv('LASTFM_API_KEY', raising=False)
    clock = [1000.0]
    lastfm_calls = []

    def open_lastfm(request, *, timeout):
        lastfm_calls.append(request.full_url)
        if 'api_key=bad-key' in request.full_url:
            raise _http_error(request.full_url, 403)
        payload = {'track': {'name': 'Ungenred Song', 'artist': {'name': 'Artist'},
                             'toptags': {'tag': [{'name': 'rock'}]}}}
        return io.BytesIO(json.dumps(payload).encode())

    iao = lastfm_access.LastFmIAO(
        now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0],
        open_fn=open_lastfm, pacer=SimpleNamespace(wait=lambda: None),
    )
    monkeypatch.setattr(lastfm, '_iao', iao)
    store.settings.set_setting('lastfm_api_key', 'bad-key')
    enrichment.save_config(store, [
        {'name': p['name'], 'enabled': p['name'] in ('lastfm', 'deezer')}
        for p in enrichment.PROVIDERS
    ])
    t1 = store.tracks.upsert_track('v1', 'Ungenred Song', 'Artist', None, 200, created_at=10)
    r1 = store.tracks.catalog_subject(t1)['recording_id']
    deezer = _healthy_provider('deezer', genre=None, year=None)
    w = _worker(store, clock, [lastfm, deezer])

    assert w.commands.drain(limit=5, priority=['ungenred song|artist'])[0] == 1
    assert deezer.calls == [t1]
    assert store.enrichment_state.enrichment_provider_jobs(r1) == ['lastfm']

    clock[0] += 1.0
    assert store.enrichment_queue.priority_enrich_batch(
        ['ungenred song|artist'], 5, clock[0] - 30 * 86400,
        providers=['lastfm', 'deezer'], now=clock[0]) == []
    assert w.commands.drain(limit=5, priority=['ungenred song|artist'])[0] == 0
    assert deezer.calls == [t1]
    hist = store.conn.execute(
        'SELECT completed_at, is_refresh FROM recording_enrichment_runs WHERE recording_id=? ORDER BY position',
        (r1,)).fetchall()
    assert [(row['completed_at'], row['is_refresh']) for row in hist] == [(1000.0, 0)]

    store.settings.set_setting('lastfm_api_key', 'good-key')
    clock[0] += 60.0
    assert w.commands.drain(limit=5, priority=['ungenred song|artist'])[0] == 1
    assert deezer.calls == [t1]
    assert store.enrichment_state.enrichment_provider_jobs(r1) == []
    assert any('api_key=good-key' in u for u in lastfm_calls)
