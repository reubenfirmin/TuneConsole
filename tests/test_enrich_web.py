"""Tools › Enrichment page: render, live stats fragment, pause toggle."""
from tests.enrichment_support import complete_entries, complete_discovered, seed_enrichment
from tests.metadata_provenance_support import metadata_provenance
import pytest

from tests.conftest import FakeClient
from tests.store_fixture_support import bounded_consumer_schema, file_consumer_store as store
from tests.web_support import account_client


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('rock', 'Rock'), ('pop', 'Pop'))) as schema:
        yield schema


@pytest.fixture(autouse=True)
def enrichment_routes_only(monkeypatch, enrichment_template_bytecode):
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, enrich

    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [
        app_update.build(ctx), audio_vibes.build(ctx), enrich.build(ctx)])
    templates = webapp.Jinja2Templates

    def compiled_templates(*args, **kwargs):
        result = templates(*args, **kwargs)
        result.env.bytecode_cache = enrichment_template_bytecode
        return result

    monkeypatch.setattr(webapp, 'Jinja2Templates', compiled_templates)


@pytest.fixture(scope='module')
def enrichment_template_bytecode(tmp_path_factory):
    from jinja2 import FileSystemBytecodeCache

    return FileSystemBytecodeCache(str(tmp_path_factory.mktemp('enrichment-bytecode')))


def _client(store):
    return account_client(store, now=1000.0, background_work=False, backend_options={'use_uvloop': True})[0]


def _seed(store):
    t1 = store.tracks.upsert_track("v1", "A", "X", None, 200)
    t2 = store.tracks.upsert_track("v2", "B", "Y", None, 200)
    seed_enrichment(store, t1, "Rock", "1999")
    complete_entries(store, [t1], now=5.0)                 # 1 of 2 processed, has genre+year
    return t1, t2


def test_youtube_year_is_shown_and_can_be_selected_in_the_existing_resolver(store):
    from tests.test_youtube_release_year import VIDEO, RELEASE, known_source, compare_years

    entry = known_source(store)
    store.tracks.retain_youtube_year(entry, VIDEO, '2001', album_browse_id=RELEASE, now=100)
    compare_years(store, entry, '2000')
    with _client(store) as client:
        response = client.get('/enrich/conflicts')
        assert response.status_code == 200
        assert 'Game Over (Extended Mix)' in response.text
        assert 'YouTube Music' in response.text
        assert 'value="2001"' in response.text and 'value="2000"' in response.text
        response = client.post(f'/enrich/conflicts/{entry}/year', data={'value': '2001'},
                               headers={'HX-Request': 'true'})
        assert response.status_code == 200
        assert 'YouTube Music' in response.text and 'Your choice' in response.text
        assert store.tracks.get_track_enrichment(entry)[1] == '2001'
        assert store.enrichment_reports.outstanding_conflicts() == 0


def test_enrich_page_renders_coverage(store):
    _seed(store)
    response = _client(store).get("/enrich")
    assert response.status_code == 200
    html = response.text
    assert "Enrichment" in html
    for label in ("Genre", "Year", "BPM", "Danceability"):
        assert f'<span class="cov-label">{label}</span>' in html
    assert "Checked at least once" in html
    assert "Song details awaiting review" in html
    assert '<span class="cov-label">Energy</span>' not in html
    assert "In queue" in html and "Open conflicts" in html


def test_stats_fragment_reflects_state(store):
    _seed(store)
    html = _client(store).get("/enrich/stats").text
    assert 'state-queued' in html
    assert 'state-running' not in html
    assert '>50%</span>' in html
    assert 'href="/enrich/queue"' in html
    assert 'href="/enrich/processed"' in html
    assert 'href="/enrich/conflicts"' in html
    assert "Checked at least once" in html


def test_provider_chart_shows_counts_denominators_and_missing_checks(store, monkeypatch):
    first, second = _seed(store)
    monkeypatch.setattr(store.enrichment_reports, 'now_fn', lambda: 1000.)
    for entry, fields in ((first, {'genre': 'Rock'}), (second, {})):
        track = store.tracks.catalog_subject(entry)
        if fields:
            store.metadata_choices.select(entry, 'genre', 'Rock', 'musicbrainz', now=999.)
        store.enrichment_state.record_enrichment_attempt(track['identity_key'], 'musicbrainz', fields, now=999.)
    store.enrichment_queue.finish_run()
    client = _client(store)
    response = client.get('/enrich/providers')
    assert response.status_code == 200
    html = response.text
    assert 'Genre suggestions' in html and 'Selected genres' in html
    assert 'Checks where MusicBrainz suggested a genre / completed checks for MusicBrainz.' in html
    assert 'Genres selected from MusicBrainz / genres selected from all providers.' in html
    assert 'Manual choices and older genres without a matching provider result are excluded.' in html
    assert '<table' not in html and 'All genres' not in html
    assert 'divided by' not in html and 'enrich-provider-note' not in html
    assert '50%</span>' in html and '100%</span>' in html
    assert '1 / 2' in html
    assert '1 / 1' in html
    assert html.count('class="enrich-provider-metric"') == 14
    assert 'This run' not in html
    assert 'Wikidata looks for' not in html and 'personal API token' not in html
    for label in ('MusicBrainz', 'AcousticBrainz', 'Wikidata', 'Last.fm', 'Discogs', 'Deezer', 'iTunes Search'):
        assert label in html
    page = client.get('/enrich').text
    assert 'Genre suggestions and selections' in page
    assert 'aria-labelledby="enrich-provider-title"' in page
    assert 'hx-get="/enrich/providers" hx-trigger="load, every 30s [document.visibilityState === \'visible\' && document.querySelector(\'#enrich-stats [data-enrich-active]\')?.dataset.enrichActive === \'1\']"' in page
    assert 'past seven days' not in page


@pytest.mark.parametrize('active,prior,bars', [(True, True, 28), (True, False, 14), (False, True, 14)])
def test_provider_chart_compares_time_ranges_without_synthetic_providers(store, monkeypatch, active, prior, bars):
    rows = [dict(provider='musicbrainz', checked=2, offered=1, used=1,
                 run_checked=1, run_offered=1, run_used=1,
                 offer_pct=50., run_offer_pct=100., win_pct=100., run_win_pct=100.)]
    monkeypatch.setattr(store.enrichment_reports, 'provider_outcomes', lambda **_: {
        'providers': rows, 'wins': 1, 'run_wins': 1, 'has_prior': prior,
        'total': 4, 'run_total': 4, 'run_id': 'repeat' if active else None})
    runs = [{'id': 'earlier'}, {'id': 'repeat'}]
    monkeypatch.setattr(store.enrichment_reports, 'run_timelines', lambda: runs)
    html = _client(store).get('/enrich/providers').text
    assert html.count('class="enrich-provider-row"') == 7
    assert html.count('class="enrich-provider-metric"') == bars
    assert html.count('class="enrich-provider-pair"') == 14
    assert html.count('class="enrich-provider-metric-name">Genre suggestions</span>') == 7
    assert html.count('class="enrich-provider-metric-name">Selected genres</span>') == 7
    assert html.count('class="provider-icon provider-icon--') == 7
    assert '<small>' not in html
    assert ('Current run' in html) == (active and prior)
    assert '--provider-color:var(--enrich-series-all)' in html
    if active and prior:
        assert '--provider-color:var(--enrich-series-2)' in html
    for name in ('manual', 'legacy_resolution', 'unattributed'):
        assert f'data-provider="{name}"' not in html
    assert '1 / 1' in html and '1 / 2' in html
    assert '1 / 4' not in html
    assert '<table' not in html and 'enrich-provider-note' not in html


def test_chart_shows_every_reenrichment_run_and_latest_count(store):
    first, _second = _seed(store)
    recording = store.tracks.catalog_subject(first)['recording_id']
    store.enrichment_queue.finish_run()
    store.enrichment_queue.mark_recordings_enriched([recording], now=20.0)
    store.enrichment_queue.finish_run()
    store.enrichment_queue.mark_recordings_enriched([recording], now=30.0)
    html = _client(store).get('/enrich/stats').text
    assert 'Checked at least once' in html
    assert 'First checks · 1 track' in html
    assert 'Latest run · 1 track' in html
    assert 'enrich-first-line' in html
    assert html.count('class="enrich-series enrich-repeat-series') == 2
    assert html.count('<title>') == 3
    assert 'enrich-run-label' not in html and 'enrich-run-leader' not in html
    assert '--run-color: var(--enrich-series-1)' in html
    assert '--run-color: var(--enrich-series-2)' in html
    assert 'enrich-run-key' not in html


def test_current_repeat_run_bars_count_refreshed_library_tracks_only(store):
    first, second = _seed(store)
    assert 'cov-bar-run' not in _client(store).get('/enrich/stats').text
    store.enrichment_queue.finish_run()
    complete_entries(store, [first], now=20.0)
    html = _client(store).get('/enrich/stats').text
    assert html.count('cov-bar-run') == 4
    assert 'Current re-enrichment · 1 track' in html
    assert '>50%</span>' in html
    assert '1/2' in html
    assert '>0%</span>' in html
    assert '0/2' in html
    store.enrichment_queue.finish_run()
    assert 'cov-bar-run' not in _client(store).get('/enrich/stats').text


@pytest.mark.parametrize('days', [(0, 40), (0, 40, 100)])
def test_chart_keeps_every_recorded_run_across_months(store, days):
    first, _ = _seed(store)
    recording = store.tracks.catalog_subject(first)['recording_id']
    store.enrichment_queue.finish_run()
    for day in days:
        store.enrichment_queue.mark_recordings_enriched([recording], now=1_700_000_000 + day * 86400)
        store.enrichment_queue.finish_run()
    html = _client(store).get('/enrich/stats').text
    assert 'Latest run · 1 track' in html
    assert html.count('class="enrich-series enrich-repeat-series') == len(days)


def test_run_history_reuses_one_response_and_refreshes_after_completion_or_scope_changes(store, monkeypatch):
    from unittest.mock import Mock
    from yt_playlist.enrich import reporting

    # Exercise production reader lifetimes rather than the module fixture's
    # reused, untracked reporting reader.
    monkeypatch.delattr(store, 'read_view')
    first, _ = _seed(store)
    recording = store.tracks.catalog_subject(first)['recording_id']
    summarize = Mock(wraps=reporting.run_timelines)
    monkeypatch.setattr(reporting, 'run_timelines', summarize)
    client = _client(store)
    with store.read_view(pinned=True) as reader:
        runs = reader.enrichment_reports.run_timelines()
        assert runs == []  # The initial pass is not a repeat-run series.
        assert reader.enrichment_reports.run_timelines() == runs
        assert summarize.call_count == 1
    summarize.reset_mock()
    for expected in range(1, 4):
        assert 'Checked at least once' in client.get('/enrich/stats').text
        assert summarize.call_count == expected
    summarize.reset_mock()
    store.tracks.set_track_genre(first, 'Pop')
    assert 'Checked at least once' in client.get('/enrich/stats').text
    assert summarize.call_count == 1
    store.enrichment_queue.finish_run()
    store.enrichment_queue.mark_recordings_enriched([recording], now=20.0)
    assert 'Latest run · 1 track' in client.get('/enrich/stats').text
    assert summarize.call_count == 2
    with store.read_view(pinned=True) as reader:
        runs = reader.enrichment_reports.run_timelines()
        assert len(runs) == 1
        assert reader.enrichment_reports.run_timelines() == runs
        assert summarize.call_count == 3
    with store.conn:
        store.conn.execute('UPDATE recordings SET has_saved_source=0 WHERE id=?', (recording,))
    assert 'No checks recorded yet' in client.get('/enrich/stats').text
    assert summarize.call_count == 4


def test_queue_distinguishes_first_passes_from_refreshes_without_double_counting(store):
    _seed(store)
    store.discovery.upsert_discovered_track("a|x", "v1", "A", "X", None, None,
                                           None, None, "radio:seed", 10.0)
    configuration = {name: {"fingerprint": "old", "status": "available"}
                     for name in ("musicbrainz", "lastfm")}
    store.enrichment_state.reconcile_provider_configuration(configuration)
    store.enrichment_state.reconcile_provider_configuration({
        name: {**value, "fingerprint": "new"} for name, value in configuration.items()})
    assert store.enrichment_reports.queue_stats() == {"total": 2, "first_pass": 1, "refresh": 1}
    c = _client(store)
    for path in ("/enrich", "/enrich/stats"):
        html = c.get(path).text
        assert 'Checked at least once' in html
        assert '>50%</span>' in html
        assert 'Checks up to date' not in html
    detail = c.get("/enrich/queue").text
    assert ">First enrichment</td>" in detail and ">Re-enrichment</td>" in detail
    assert 'Tracks checked at least once' in c.get('/enrich/processed').text
    store.enrichment_state.reconcile_provider_configuration({
        name: {**value, "status": "disabled"} for name, value in configuration.items()})
    assert store.enrichment_reports.queue_stats() == {"total": 1, "first_pass": 1, "refresh": 0}


def test_saved_retry_shows_sleeping_without_provider_diagnostics(store):
    tid = store.tracks.upsert_track("retry", "Retry", "Artist", None, 200)
    track = store.tracks.catalog_subject(tid)
    store.enrichment_state.record_enrichment_attempt(track["identity_key"], "musicbrainz", {}, retry=True,
        now=990, error="bad <response>", retry_after=1090)
    html = _client(store).get("/enrich/stats").text
    assert 'state-retry' in html
    assert "Sleeping" in html
    assert "Next attempt" not in html and "bad &lt;response&gt;" not in html
    assert "0 tracks enriched in the past 60 seconds" in html
    assert 'Checked at least once' in html and '>0%</span>' in html


def test_banner_counts_successful_provider_check_before_full_pass_finishes(store):
    entry = store.tracks.upsert_track('partial', 'Partial', 'Artist', None, 200)
    key = store.tracks.catalog_subject(entry)['identity_key']
    store.enrichment_state.record_enrichment_attempt(key, 'itunes', {'genre': 'House'}, now=999)
    store.enrichment_state.record_enrichment_attempt(key, 'wikidata', {}, retry=True, now=999,
                                                     error='provider timeout')
    html = _client(store).get('/enrich/stats').text
    assert '1 track enriched in the past 60 seconds' in html
    assert 'Checked at least once' in html and '>0%</span>' in html


def test_optional_artwork_retry_does_not_change_metadata_status(store):
    from yt_playlist.providers.coverart import CoverResult
    tid = store.tracks.upsert_track("art", "Art", "Artist", None, 200)
    complete_entries(store, [tid], now=900)
    store.enrichment_state.record_artwork_result(tid, ["release"], CoverResult("retry", retry_in=90), 990)
    html = _client(store).get("/enrich/stats").text
    assert "Artwork retries" not in html
    assert 'state-idle' in html
    assert 'Checked at least once' in html and '>100%</span>' in html


def test_one_queue_counts_and_pages_library_and_discovery_in_shared_order(store):
    from tests.recommendation_support import seed_publication_subjects

    discoveries = [{'key': f'new{i}|artist', 'video_id': f'new{i}',
                    'title': f'Discovery song {i}', 'artist': 'Artist', 'created_at': float(i)}
                   for i in range(41)]
    # Queue ordering consumes completed ingestion, with genuine library and
    # discovery memberships and interleaved recording creation times.
    seed_publication_subjects(store, [
        {'key': 'library song|artist', 'video_id': 'lib', 'title': 'Library song',
         'artist': 'Artist', 'created_at': 39.5}, *discoveries],
        discoveries=[row['key'] for row in discoveries])
    c = _client(store)
    stats = c.get("/enrich/stats").text
    assert '<span class="v">42</span>' in stats
    assert "scope=discovery" not in stats
    first = c.get("/enrich/queue").text
    assert "Discovery song 40" in first and "Library song" in first
    assert first.index("Discovery song 40") < first.index("Library song") < first.index("Discovery song 39")
    assert 'page=2"' in first and "Enrichment queues" not in first
    second = c.get("/enrich/queue?page=2").text
    assert "Discovery song 0" in second and "Discovery song 1" in second
    assert "Library song" not in second
    # Previously shared bookmarks cannot select a separate queue anymore.
    assert "Library song" in c.get("/enrich/queue?scope=discovery").text


def test_discovery_completions_appear_in_live_progress(store):
    store.discovery.upsert_discovered_track("new|artist", "new", "New", "Artist", None, None,
                                  None, None, "radio:seed", 100.0)
    complete_discovered(store, ["new|artist"], 998.0)
    html = _client(store).get("/enrich/stats").text
    assert "1 track enriched in the past 60 seconds" in html
    assert 'Checked at least once' in html and '>100%</span>' in html
    processed = _client(store).get("/enrich/processed").text
    assert "New" in processed and "2s ago" in processed


def test_toggle_pauses_and_resumes(store):
    _seed(store)
    c = _client(store)
    assert store.settings.get_setting("enrich_worker_enabled", "1") == "1"
    frag = c.post("/enrich/toggle").text
    assert store.settings.get_setting("enrich_worker_enabled") == "0"   # paused
    assert "Resume worker" in frag and "Paused" in frag
    c.post("/enrich/toggle")
    assert store.settings.get_setting("enrich_worker_enabled") == "1"   # resumed


def test_banner_shows_worker_state_without_changing_to_provider_messages(store):
    _seed(store)
    c = _client(store)
    worker = c.app.state.ctx.enrich_worker
    worker._busy = True
    worker._update_activity(state="running", text="Looking up B with Discogs.")
    html = c.get("/enrich/stats").text
    assert 'state-running' in html
    assert "Enriching" in html and "Looking up B with Discogs." not in html
    worker._update_activity(state="waiting", text="Waiting for a newer lookup.")
    waiting = c.get("/enrich/stats").text
    assert 'state-waiting' in waiting
    assert "Sleeping" in waiting and "Waiting for a newer lookup." not in waiting
    worker._update_activity(state="retrying", text="Retrying a provider lookup.")
    retrying = c.get("/enrich/stats").text
    assert 'state-retrying' in retrying
    assert "Retrying" in retrying and "Retrying a provider lookup." not in retrying
    assert '0 tracks enriched in the past 60 seconds' in retrying


@pytest.mark.parametrize("availability", ["disabled", "unavailable"])
def test_no_providers_explains_why_queue_cannot_run(store, monkeypatch, availability):
    from functools import partial
    from unittest.mock import Mock
    from yt_playlist.enrich import artwork
    from yt_playlist.providers import enrichment
    from yt_playlist.providers.base import EnrichmentResult
    from yt_playlist.providers.waterfall import run_waterfall

    checked, pending = _seed(store)
    probed = []

    class Provider:
        name = "musicbrainz"
        ready = availability == "disabled"
        def available(self, _store): return self.ready
        def tripped(self): return False
        def probe(self, track, _store):
            probed.append(track["id"])
            return EnrichmentResult(self.name, {"genre": "Rock", "year": "2004"})

    provider = Provider()
    enrichment.save_config(store, [{"name": p["name"],
                                    "enabled": availability == "unavailable" and p["name"] == provider.name}
                                   for p in enrichment.PROVIDERS])
    c = _client(store)
    worker = c.app.state.ctx.enrich_worker
    worker.waterfall_fn = partial(run_waterfall, registry={provider.name: provider})
    art_retry = Mock(return_value=0)
    monkeypatch.setattr(artwork, "retry_due", art_retry)
    def timestamps():
        tracks = [store.tracks.track_detail(video_id) for video_id in ('v1', 'v2')]
        return [(track['id'], track['first_enriched_at'], track['last_enriched_at']) for track in tracks]
    before = timestamps()
    assert worker.drain_once() == 0
    html = c.get("/enrich/stats").text
    assert "Needs setup" in html
    assert 'href="/setup?tab=enrichment"' in html
    assert store.enrichment_reports.queue_remaining() == 1
    assert timestamps() == before and not probed and not worker.busy
    art_retry.assert_called_once()
    # Optional artwork remains independent of provider setup and metadata completion.
    art_retry.return_value = 1
    assert worker.drain_once() == 1
    assert timestamps() == before and store.enrichment_reports.queue_remaining() == 1
    assert 'state-blocked' in c.get("/enrich/stats").text
    assert 'state-paused' in c.post("/enrich/toggle").text
    assert worker.drain_once() == 0
    assert art_retry.call_count == 2
    c.post("/enrich/toggle")
    assert 'state-blocked' in c.get("/enrich/stats").text
    provider.ready = True
    enrichment.save_config(store, [{"name": p["name"], "enabled": p["name"] == provider.name}
                                   for p in enrichment.PROVIDERS])
    art_retry.return_value = 0
    assert worker.drain_once(limit=1) == 1
    assert probed == [pending]
    assert store.tracks.get_track_enrichment(pending) == ("Rock", "2004")
    assert timestamps()[1][1:] == (1000.0, 1000.0)
    assert "Needs setup" not in c.get("/enrich/stats").text
    # Re-enabling also schedules ordinary provider coverage for the previously checked track.
    assert worker.drain_once() == 1
    assert probed == [pending, checked]
    assert timestamps()[0][1:] == (5.0, 1000.0)
    assert worker.drain_once() == 0
    assert 'state-idle' in c.get("/enrich/stats").text


@pytest.mark.parametrize("view", ["queue", "processed", "conflicts"])
def test_detail_empty_states_and_page_validation(store, view):
    c = _client(store)
    assert c.get(f"/enrich/{view}").status_code == 200
    assert c.get(f"/enrich/{view}?page=0").status_code == 422
    assert c.get(f"/enrich/{view}?page=999").status_code == 200


def test_queue_and_processed_details_are_separate_and_paginated(store):
    from tests.recommendation_support import seed_publication_subjects

    seed_publication_subjects(store, [
        {'key': f'queue song {i:02}|artist', 'video_id': f'vid{i}',
         'title': f'Queue song {i:02}', 'artist': 'Artist', 'created_at': 1.0}
        for i in range(41)])
    ids = sorted(store.tracks.track_ids_for_videos(f'vid{i}' for i in range(41)).values())
    done = store.tracks.upsert_track("done", "Completed song", "Artist", None, 200)
    complete_entries(store, [done], 995.0)
    c = _client(store)
    first = c.get("/enrich/queue").text
    second = c.get("/enrich/queue?page=2").text
    assert "Queue song 00" in first and "Queue song 40" not in first
    assert "Queue song 40" in second and "Queue song 00" not in second
    assert "Completed song" not in first + second
    processed = c.get("/enrich/processed").text
    assert "Completed song" in processed and "Queue song" not in processed
    assert "No core fields found" in processed and "5s ago" in processed
    assert [t["id"] for t in store.enrichment_queue.next_enrich_batch(1, 40)] == [ids[-1]]


def test_conflicts_show_current_and_provider_values_and_resolve_explicit_choice(store):
    tid, other = _seed(store)
    store.enrichment.upsert_conflict(tid, "genre", [{"provider": "musicbrainz", "value": "Rock"},
                                         {"provider": "discogs", "value": "Pop"}])
    c = _client(store)
    html = c.get("/enrich/conflicts").text
    assert 'class="conflict-choice is-current"' in html
    assert 'aria-label="Rock"' in html and ' checked>' in html
    assert 'value="Pop"' in html and 'value="Rock"' in html
    assert 'target="_blank"' in html
    assert "Reported by" in html and "MusicBrainz" in html
    assert "You can always fix these later from an album or playlist page" in html
    assert 'class="conflict-help-icon"' in html
    assert "Keep selected value" not in html
    # Bad requests cannot write arbitrary values or affect a different track.
    assert c.post(f"/enrich/conflicts/{tid}/genre", data={"value": "Invented"}).status_code == 400
    assert c.post(f"/enrich/conflicts/{other}/genre", data={"value": "Pop"}).status_code == 400
    assert c.post(f"/enrich/conflicts/{tid}/title", data={"value": "Pop"}).status_code == 400
    assert store.tracks.get_track_enrichment(tid)[0] == "Rock"
    result = c.post(f"/enrich/conflicts/{tid}/genre", data={"value": "Pop"})
    assert result.status_code == 200 and "No open conflicts" in result.text
    assert store.tracks.get_track_enrichment(tid)[0] == "Pop"
    assert store.enrichment_reports.queue_remaining() == 1  # reviewing conflicts never stalls or requeues work


def test_conflict_breakdown_distinguishes_support_from_missing_values(store):
    first, second = _seed(store)
    third = store.tracks.upsert_track('v3', 'C', 'Z', None, 200)
    fourth = store.tracks.upsert_track('v4', 'D', 'W', None, 200)
    store.tracks.set_track_genre(second, 'Pop')
    store.tracks.set_track_genre(fourth, 'House')
    for track, candidates in (
        (first, [('musicbrainz', 'Rock'), ('discogs', 'Pop')]),
        (second, [('musicbrainz', 'Pop'), ('discogs', 'Pop'), ('lastfm', 'Rock')]),
        (third, [('musicbrainz', 'Rock'), ('discogs', 'Pop')]),
        (fourth, [('musicbrainz', 'Rock'), ('discogs', 'Pop')]),
    ):
        store.enrichment.upsert_conflict(track, 'genre',
            [{'provider': provider, 'value': value} for provider, value in candidates], now=999)
    assert store.enrichment_reports.conflict_support_breakdown() == {
        'corroborated': 1, 'single': 1, 'no_value': 1, 'no_support': 1}
    html = _client(store).get('/enrich/conflict-breakdown').text
    assert '4 song details awaiting review' in html
    for label in ('Two or more sources agree', 'One source agrees', 'Song detail is missing',
                  'No saved source answer agrees'):
        assert label in html
    assert html.count('>25%</strong>') == 4


def test_click_save_returns_confirmation_and_allows_another_choice(store):
    tid, _ = _seed(store)
    store.enrichment.upsert_conflict(tid, "genre", [{"provider": "musicbrainz", "value": "Rock"},
                                         {"provider": "discogs", "value": "Pop"}])
    c = _client(store)
    url = f"/enrich/conflicts/{tid}/genre"
    for choice in ("Rock", "Pop", "Rock"):
        response = c.post(url, data={"value": choice}, headers={"HX-Request": "true"})
        assert response.status_code == 200
        assert '<section class="conflict-track enrich-conflict"' in response.text
        assert "is-saved" in response.text and "Saved" in response.text
        assert "Your choice" in response.text
        assert "<html" not in response.text
        assert store.tracks.get_track_enrichment(tid)[0] == choice
        assert store.enrichment_reports.outstanding_conflicts() == 0


def _keep_current_value(store, tid, *, user_choice):
    assert metadata_provenance(store, tid)['fields']['genre'] == {
        'value':'My own genre','override':user_choice,
        'source':'user' if user_choice else 'legacy_unknown'}
    store.enrichment.upsert_conflict(tid, "genre", [{"provider": "musicbrainz", "value": "Rock"},
                                         {"provider": "discogs", "value": "Pop"}])
    c = _client(store)
    body = c.get("/enrich/conflicts").text
    assert 'value="My own genre"' in body
    assert ("Your choice" if user_choice else "Saved locally; original source not recorded") in body
    response = c.post(f"/enrich/conflicts/{tid}/genre", data={"value": "My own genre"},
                      headers={"HX-Request": "true"})
    assert response.status_code == 200 and "Saved" in response.text
    assert "Your choice" in response.text
    assert store.tracks.get_track_enrichment(tid)[0] == "My own genre"
    assert metadata_provenance(store, tid)['fields']['genre'] == {
        'value':'My own genre','override':True,'source':'conflict_resolution'}
    assert store.enrichment_reports.outstanding_conflicts() == 0


def test_current_value_outside_provider_candidates_can_be_kept(store):
    tid, _ = _seed(store)
    store.tracks.set_track_genre(tid, "My own genre")
    _keep_current_value(store, tid, user_choice=True)


def test_conflict_review_is_paginated(store):
    from tests.recommendation_support import seed_publication_subjects

    seed_publication_subjects(store, [
        {'key': f'conflict song {i:02}|artist', 'video_id': f'vid{i}',
         'title': f'Conflict song {i:02}', 'artist': 'Artist', 'duration_s': 200}
        for i in range(21)])
    for tid in store.tracks.track_ids_for_videos(f'vid{i}' for i in range(21)).values():
        store.enrichment.upsert_conflict(tid, "genre", [{"provider": "a", "value": "Rock"},
                                             {"provider": "b", "value": "Pop"}])
    c = _client(store)
    assert "Conflict song 20" not in c.get("/enrich/conflicts").text
    second = c.get("/enrich/conflicts?page=2").text
    assert "Conflict song 20" in second and "Conflict song 00" not in second


def test_enrich_providers_succeeds_under_readonly_http_middleware_with_empty_outcomes(file_backed_store):
    import json
    import time
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app

    store = file_backed_store
    first, second = _seed(store)
    rec1 = store.tracks.catalog_subject(first)['recording_id']
    rec2 = store.tracks.catalog_subject(second)['recording_id']
    # Seed enrichment_provider_state rows without outcomes rows and status in ('found', 'no_match').
    store.conn.execute(
        'INSERT INTO enrichment_provider_state(recording_id, provider, cycle, at, status, failures, retry_at, error) '
        "VALUES (?, 'musicbrainz', 0, 100.0, 'found', 0, 0.0, ''), "
        "(?, 'lastfm', 0, 101.0, 'no_match', 0, 0.0, '')",
        (rec1, rec2),
    )
    store.conn.commit()

    app = create_app(store, lambda: {}, now_fn=lambda: 200.0, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        response = client.get('/enrich/providers')
        assert response.status_code == 200
        assert 'class="enrich-provider-row"' in response.text
        assert 'data-provider="musicbrainz"' in response.text
        assert 'data-provider="lastfm"' in response.text
        # Background coordinator backfill persists the missing outcomes without blocking or writing on HTTP.
        deadline = time.monotonic() + 5.0
        rows = {}
        while time.monotonic() < deadline:
            rows = {
                prov: (completed_at, bool(found), genre)
                for prov, completed_at, found, genre in store.conn.execute(
                    'SELECT provider, completed_at, found, offered_genre '
                    'FROM enrichment_provider_outcomes WHERE recording_id IN (?, ?) ORDER BY position',
                    (rec1, rec2),
                ).fetchall()
            }
            if 'musicbrainz' in rows and 'lastfm' in rows:
                break
            time.sleep(0.05)
        assert rows.get('musicbrainz') == (100.0, True, None)
        assert rows.get('lastfm') == (101.0, False, None)
        # Subsequent poll succeeds cleanly with no remaining missing outcomes.
        second_response = client.get('/enrich/providers')
        assert second_response.status_code == 200
