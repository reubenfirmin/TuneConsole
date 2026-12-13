"""The enrichment waterfall harness: ordering/fill, logging, MBID hand-off, conflicts, control flow."""
import io
import json
import time
import urllib.error

import pytest

from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.providers.waterfall import run_waterfall


class FakeProv:
    def __init__(self, name, by_title=None, avail=True):
        self.name = name
        self._by_title = by_title or {}          # {title: {field: value}}
        self._avail = avail
        self.calls = []

    def probe(self, track, store):
        self.calls.append(track["title"])
        return EnrichmentResult(self.name, dict(self._by_title.get(track["title"], {})))

    def available(self, store):
        return self._avail

    def tripped(self):
        return False

def _cfg(*names_enabled):
    return [{"name": n, "label": n.title(), "enabled": e} for n, e in names_enabled]


def _track(store, title="Hyperballad", artist="Bjork"):
    tid = store.tracks.upsert_track("v_" + title, title, artist, None, 200)
    return {"id": tid, "video_id": "v_" + title, "title": title, "artist": artist,
            "mb_recording_id": None}


def _run(store, tracks, providers, config, **kw):
    registry = {p.name: p for p in providers}
    events = []
    run_waterfall(store, tracks, config, events.append, registry=registry, **kw)
    return events


def test_first_in_order_fills_and_disagreement_is_recorded(store):
    t = _track(store)
    mb = FakeProv("musicbrainz", {"Hyperballad": {"genre": "Electronic", "year": "1995"}})
    dc = FakeProv("discogs", {"Hyperballad": {"genre": "Art Pop", "year": "1995"}})
    _run(store, [t], [mb, dc], _cfg(("musicbrainz", True), ("discogs", True)))
    # first provider in order wins the canonical fill
    assert store.tracks.get_track_enrichment(t["id"]) == ("Electronic", "1995")
    # genre disagreement recorded (year agrees -> no year conflict)
    reports = store.enrichment_reports
    assert reports.outstanding_conflicts() == 1
    conflict = reports.enrichment_conflict_detail(t['id'], 'genre')
    assert conflict['field'] == 'genre'
    for finding in ({'provider': 'musicbrainz', 'value': 'Electronic'}, {'provider': 'discogs', 'value': 'Art Pop'}):
        assert finding in [{key: row[key] for key in ('provider', 'value')} for row in conflict['candidates']]
        assert finding in reports.repository.provider_findings(t['id'], 'genre')
    years = reports.repository.provider_findings(t['id'], 'year')
    assert {'provider': 'musicbrainz', 'value': '1995'} in years
    assert {'provider': 'discogs', 'value': '1995'} in years


@pytest.mark.parametrize('first,later', [('Rock', 'Psychedelic Rock'), ('Psychedelic Rock', 'Rock')])
def test_reported_parent_is_shared_agreement_across_provider_order(store, first, later):
    track = _track(store)
    mb = FakeProv('musicbrainz', {'Hyperballad': {'genre': first}})
    lf = FakeProv('lastfm', {'Hyperballad': {'genre': later}})
    _run(store, [track], [mb, lf], _cfg(('musicbrainz', True), ('lastfm', True)))
    assert store.tracks.get_track_enrichment(track['id'])[0] == 'Rock'
    assert store.enrichment_reports.outstanding_conflicts() == 0


def test_sibling_genres_still_follow_provider_order_and_record_disagreement(store):
    track = _track(store)
    mb = FakeProv('musicbrainz', {'Hyperballad': {'genre': 'Acid Techno'}})
    lf = FakeProv('lastfm', {'Hyperballad': {'genre': 'Dub Techno'}})
    _run(store, [track], [mb, lf], _cfg(('musicbrainz', True), ('lastfm', True)))
    assert store.tracks.get_track_enrichment(track['id'])[0] == 'Acid Techno'
    assert store.enrichment_reports.outstanding_conflicts() == 1


def test_mbid_from_first_provider_is_visible_to_later_one(store):
    t = _track(store)
    mb = FakeProv("musicbrainz", {"Hyperballad": {"mb_recording_id": "mbid-1"}})

    class NeedsMbid(FakeProv):
        def probe(self, track, store):
            self.calls.append(track["title"])
            # only yields bpm if an MBID was handed down the waterfall
            return EnrichmentResult(self.name, {"bpm": 128.0} if track.get("mb_recording_id") else {})

    ab = NeedsMbid("acousticbrainz")
    _run(store, [t], [mb, ab], _cfg(("musicbrainz", True), ("acousticbrainz", True)))
    assert store.tracks.get_track_audio(t["id"])[0] == 128.0


def test_new_musicbrainz_id_replaces_a_saved_wikidata_miss_in_the_same_pass(store):
    track = _track(store)
    subject = store.tracks.catalog_subject(track['id'])
    store.enrichment_state.record_enrichment_attempt(subject['identity_key'], 'wikidata', {}, now=100)
    prior = store.enrichment_state.enrichment_provider_state(subject['recording_id'])
    assert prior['wikidata']['status'] == 'no_match'
    recording = 'f732d6b0-a463-4a05-9893-f0c11442652c'
    mb = FakeProv('musicbrainz', {track['title']: {'mb_recording_id': recording}})
    wd = FakeProv('wikidata', {track['title']: {'year': '1995'}})

    events = _run(store, [track], [mb, wd], _cfg(('musicbrainz', True), ('wikidata', True)),
                  now_fn=lambda: 110, reuse_completed=True, include_artwork=False)

    assert wd.calls == [track['title']]
    assert store.tracks.get_track_enrichment(track['id'])[1] == '1995'
    assert events[-1]['remaining'] == 0


def test_numeric_within_tolerance_does_not_conflict(store):
    t = _track(store)
    dz = FakeProv("deezer", {"Hyperballad": {"bpm": 120.0}})
    ab = FakeProv("acousticbrainz", {"Hyperballad": {"bpm": 121.0}})
    _run(store, [t], [dz, ab], _cfg(("deezer", True), ("acousticbrainz", True)))
    assert store.enrichment_reports.outstanding_conflicts() == 0


def test_disabled_provider_is_skipped(store):
    t = _track(store)
    mb = FakeProv("musicbrainz", {"Hyperballad": {"genre": "Rock"}})
    dc = FakeProv("discogs", {"Hyperballad": {"genre": "Pop"}})
    _run(store, [t], [mb, dc], _cfg(("musicbrainz", True), ("discogs", False)))
    assert dc.calls == []                          # discogs never probed
    assert store.tracks.get_track_enrichment(t["id"])[0] == "Rock"


def test_unavailable_provider_is_skipped_with_notice(store):
    t = _track(store)
    lf = FakeProv("lastfm", {"Hyperballad": {"genre": "Pop"}}, avail=False)
    mb = FakeProv("musicbrainz", {"Hyperballad": {"genre": "Rock"}})
    events = _run(store, [t], [lf, mb], _cfg(("lastfm", True), ("musicbrainz", True)))
    assert lf.calls == []
    assert any("no API key" in e.get("text", "") for e in events)


def test_should_stop_halts_before_processing(store):
    t = _track(store)
    mb = FakeProv("musicbrainz", {"Hyperballad": {"genre": "Rock"}})
    _run(store, [t], [mb], _cfg(("musicbrainz", True)), should_stop=lambda: True)
    assert mb.calls == []


def test_tracks_skipped_after_provider_breaker_are_not_reported_as_attempted(store):
    tracks = [_track(store, f"Song {i}") for i in range(3)]

    class TripsAfterFirst(FakeProv):
        def probe(self, track, store):
            result = super().probe(track, store)
            self.dead = True
            return result
        def tripped(self):
            return getattr(self, "dead", False)

    provider = TripsAfterFirst("musicbrainz")
    attempted = run_waterfall(
        store, tracks, _cfg(("musicbrainz", True)), lambda _e: None,
        registry={"musicbrainz": provider})
    assert attempted == []                       # the request that tripped the breaker failed too
    assert provider.calls == ["Song 0"]


@pytest.mark.parametrize("failure,checked", [(None, True), (404, True), (429, False),
                                           (503, False), ("timeout", False)])
def test_real_provider_request_outcome_controls_completion_and_retains_audit(store, monkeypatch, failure, checked):
    from yt_playlist.providers import musicbrainz
    from yt_playlist.util.matching import identity_key

    track = _track(store)
    requests = []

    def request(req, **kwargs):
        requests.append(req.full_url)
        if failure == "timeout":
            raise TimeoutError("provider timed out")
        if failure:
            raise urllib.error.HTTPError(req.full_url, failure, "test", {}, None)
        return io.StringIO('{"recordings": []}')

    from types import SimpleNamespace
    from yt_playlist.integrations.musicbrainz import MusicBrainzIAO
    monkeypatch.setattr(musicbrainz, '_iao', MusicBrainzIAO(open_fn=request,
                        pacer=SimpleNamespace(wait=lambda: None)))
    completed = run_waterfall(store, [track], _cfg(("musicbrainz", True)), lambda e: None,
                              registry={"musicbrainz": musicbrainz})
    assert bool(completed) == checked
    assert requests
    attempts = store.enrichment_state.enrichment_attempts(identity_key("Hyperballad", "Bjork"))
    assert attempts["musicbrainz"]["status"] == ("no_match" if checked else "retry")
    assert attempts["musicbrainz"]["fields"] == {}


@pytest.mark.parametrize('runtime', [False, True])
def test_musicbrainz_retry_votes_against_reused_ranked_track_tags(store, runtime):
    if runtime:
        store.settings.set_setting('metadata_runtime_active', '1')
    store.genres.configure_catalog()
    track = _track(store)
    now = time.time()

    class RecoveringMusicBrainz(FakeProv):
        def probe(self, track, store):
            self.calls.append(track['title'])
            if len(self.calls) == 1:
                raise urllib.error.HTTPError('https://musicbrainz.org/ws/2/recording', 503,
                                             'busy', {}, None)
            return EnrichmentResult(self.name, {}, genre_tags=('Trip Hop', 'Electronic'))

    class RankedLastFm(FakeProv):
        def probe(self, track, store):
            self.calls.append(track['title'])
            return EnrichmentResult(self.name, {}, genre_tags=('Rock', 'Electronic'))

    mb, lastfm = RecoveringMusicBrainz('musicbrainz'), RankedLastFm('lastfm')
    config = _cfg(('musicbrainz', True), ('lastfm', True))
    registry = {'musicbrainz': mb, 'lastfm': lastfm}
    first = run_waterfall(store, [track], config, lambda _event: None, registry=registry,
                          now_fn=lambda: now)
    assert first == []
    assert store.tracks.get_track_enrichment(track['id'])[0] == 'Rock'
    recording_id = store.tracks.catalog_subject(track['id'])['recording_id']
    saved = store.enrichment_state.enrichment_provider_state(recording_id)['lastfm']
    assert saved['genre_tags'] == ('Rock', 'Electronic')
    assert saved['run_id']

    second = run_waterfall(store, [track], config, lambda _event: None, registry=registry,
                           now_fn=lambda: now + 31, reuse_completed=True)
    assert second == [track['id']]
    assert mb.calls == ['Hyperballad', 'Hyperballad']
    assert lastfm.calls == ['Hyperballad']
    assert store.tracks.get_track_enrichment(track['id'])[0] == 'Electronic'
    if not runtime:
        assert store.enrichment.repository.genre_refresh_input(recording_id)['source'] == 'musicbrainz'
    assert store.enrichment_reports.outstanding_conflicts() == 0


@pytest.mark.parametrize('runtime', [False, True])
@pytest.mark.parametrize('old_provider_fails', [False, True])
def test_new_musicbrainz_coverage_rechecks_older_answer_without_ranked_tags(
        store, monkeypatch, runtime, old_provider_fails):
    if runtime:
        store.settings.set_setting('metadata_runtime_active', '1')
    store.genres.configure_catalog()
    track = _track(store)
    now = time.time()
    legacy = {'active': True}

    class RankedLastFm(FakeProv):
        def probe(self, track, store):
            self.calls.append(track['title'])
            if len(self.calls) > 1:
                legacy['active'] = False
            if old_provider_fails and len(self.calls) == 2:
                raise urllib.error.HTTPError('https://ws.audioscrobbler.com/2.0/', 503,
                                             'busy', {}, None)
            return EnrichmentResult(self.name, {}, genre_tags=('Rock', 'Electronic'))

    class RankedMusicBrainz(FakeProv):
        def probe(self, track, store):
            self.calls.append(track['title'])
            return EnrichmentResult(self.name, {}, genre_tags=('Trip Hop', 'Electronic'))

    lastfm, mb = RankedLastFm('lastfm'), RankedMusicBrainz('musicbrainz')
    assert run_waterfall(store, [track], _cfg(('lastfm', True)), lambda _event: None,
                         registry={'lastfm': lastfm}, now_fn=lambda: now) == [track['id']]
    recording_id = store.tracks.catalog_subject(track['id'])['recording_id']
    store.enrichment_queue.mark_recordings_enriched([recording_id], now)
    real_state = store.enrichment_state.enrichment_provider_state

    def old_state(*args, **kwargs):
        saved = real_state(*args, **kwargs)
        if legacy['active'] and kwargs.get('include_previous') and 'lastfm' in saved:
            saved['lastfm'].pop('genre_tags', None)
            saved['lastfm'].pop('run_id', None)
        return saved

    monkeypatch.setattr(store.enrichment_state, 'enrichment_provider_state', old_state)
    config = _cfg(('musicbrainz', True), ('lastfm', True))
    registry = {'musicbrainz': mb, 'lastfm': lastfm}
    coverage = {**track, 'provider_jobs': ['musicbrainz']}
    completed = run_waterfall(store, [coverage], config, lambda _event: None,
                              registry=registry, now_fn=lambda: now + 31, reuse_completed=True)
    queued = lambda: store.conn.execute(
        "SELECT queued FROM enrichment_provider_state WHERE recording_id=? AND provider='lastfm'",
        (recording_id,)).fetchone()[0]
    if old_provider_fails:
        assert completed == []
        assert queued() == 1
        for provider in ('musicbrainz', 'lastfm'):
            store.conn.execute("INSERT INTO enrichment_provider_config(provider,fingerprint,status) "
                               "VALUES (?,'test','available') ON CONFLICT(provider) DO UPDATE SET "
                               "fingerprint='test',status='available'", (provider,))
        store.conn.commit()
        due = store.enrichment_queue.next_enrich_batch(40, providers=['musicbrainz', 'lastfm'],
                                                       now=now + 62)
        assert any(row['recording_id'] == recording_id for row in due)
        jobs = store.enrichment_state.enrichment_provider_jobs(recording_id)
        assert jobs == ['lastfm']
        completed = run_waterfall(store, [{**track, 'provider_jobs': jobs}], config,
                                  lambda _event: None, registry=registry,
                                  now_fn=lambda: now + 62, reuse_completed=True)
    assert completed == [track['id']]
    assert queued() == 0
    assert mb.calls == ['Hyperballad']
    assert lastfm.calls == ['Hyperballad'] * (3 if old_provider_fails else 2)
    assert store.tracks.get_track_enrichment(track['id'])[0] == 'Electronic'
