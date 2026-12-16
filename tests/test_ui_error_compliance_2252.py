"""Regression tests for #2252: AGENTS.md UI-error compliance and exception logging."""
import asyncio
import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing
from yt_playlist.web.app import create_app


SECRET = "internal-secret-detail-2252-never-leak"


def test_track_field_internal_value_error_does_not_leak_or_render_toast(store, monkeypatch, caplog):
    iid = store.accounts.upsert_account("main", None, True)
    pid = store.playlists.upsert_playlist(iid, "PL1", "Mix", 1, "h", 1.0)
    store.tracks.upsert_track("v0", "Song", "Artist", "Album", 200, 1, album_browse_id="MPREb_1")
    store.playlists.set_playlist_tracks(pid, [store.tracks.track_ids_for_videos(["v0"])["v0"]])
    app = create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1000.0)

    def boom(*_args, **_kwargs):
        raise ValueError(SECRET)

    monkeypatch.setattr(store.tracks, "set_track_genre", boom)
    caplog.set_level(logging.ERROR)
    with TestClient(app) as client:
        for path in (f"/playlist/{pid}/track-genre", "/album/MPREb_1/track-genre"):
            r = client.post(path, data={"video_id": "v0", "genre": "Rock"})
            assert r.status_code == 503
            assert r.headers.get("hx-reswap") == "none"
            assert SECRET not in r.text
            assert "#toasts" not in r.text and "toast-err" not in r.text
    assert SECRET in caplog.text


def test_sync_execution_keeps_raw_exception_details_out_of_setup_events(caplog):
    from yt_playlist.controllers.sync_execution import SyncExecution

    operations = Mock()
    operations.sync.side_effect = RuntimeError(SECRET)
    operations.clients.return_value = {}
    operations.accounts.return_value = [SimpleNamespace(id=1, label="Main")]
    operations.finish.side_effect = lambda result, now: result
    events = []
    command = SyncExecution(
        begin=operations.begin, synchronize=operations.sync,
        clients=operations.clients, accounts=operations.accounts,
        finish=operations.finish, now=lambda: 100.0, wake=operations.wake,
    )
    caplog.set_level(logging.WARNING)
    outcome = command.run(events.append)
    assert outcome.outcome == "failed"
    assert SECRET not in (outcome.error or "")
    assert "RuntimeError" not in (outcome.error or "")
    assert events and all(SECRET not in ev["text"] and "RuntimeError" not in ev["text"] for ev in events)
    for res in outcome.result["accounts"]["1"]["resources"].values():
        assert SECRET not in (res.get("message") or "")
    assert SECRET in caplog.text


def test_home_tuning_genre_picker_ignores_non_ok_error_body():
    root = Path(__file__).resolve().parents[1]
    script = root / "src/yt_playlist/web/static/home-tuning.js"
    node_code = f"""
const fs = require('fs');
const vm = require('vm');
const bars = {{ innerHTML: '<div class="keep">existing</div>' }};
let processed = 0;
const sandbox = {{
  console,
  encodeURIComponent,
  Number,
  AbortController,
  window: {{ addEventListener() {{}}, htmx: {{ process() {{ processed += 1; }} }} }},
  document: {{
    addEventListener() {{}},
    getElementById(id) {{ return id === 'fp-genre-bars' ? bars : null; }},
  }},
  syncMixTuningIndicator() {{}},
  scheduleMixTuningExpiry() {{}},
  fetch: () => Promise.resolve({{
    ok: false,
    status: 503,
    headers: {{ get: () => null }},
    text: () => Promise.resolve('TuneConsole is restarting. Please wait.'),
  }}),
}};
vm.runInNewContext(fs.readFileSync({json.dumps(str(script))}, 'utf8'), sandbox);
const picker = sandbox.genrePicker();
picker.pick('jazz');
setTimeout(() => {{
  if (bars.innerHTML !== '<div class="keep">existing</div>') {{
    console.error('OVERWROTE:', bars.innerHTML);
    process.exit(1);
  }}
  if (processed !== 0) {{
    console.error('PROCESSED:', processed);
    process.exit(1);
  }}
}}, 20);
"""
    res = subprocess.run(["node", "-e", node_code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr


def test_fresh_pool_and_history_imports_sanitize_raw_exception_strings(caplog):
    from yt_playlist.controllers.history_imports import HistoryImports
    from yt_playlist.web.jobs import SyncJobs, start_fresh_pool

    caplog.set_level(logging.WARNING)
    jobs = SyncJobs()
    work = Mock()
    work.start_worker.side_effect = RuntimeError(SECRET)
    ctx = SimpleNamespace(jobs=jobs, work=work, logger=logging.getLogger("test.jobs"))
    with pytest.raises(RuntimeError):
        start_fresh_pool(ctx, {"include_genres": ["rock"]})
    job = jobs.latest("fresh_pool", {"include_genres": ["rock"]})
    assert job.done and job.outcome == "failed"
    assert SECRET not in (job.error or "")

    # HistoryImports._process sanitizes job.error & event message while logging server-side
    importer = HistoryImports(
        jobs=SyncJobs(), work=SimpleNamespace(checkpoint=lambda: None),
        settings=Mock(), history=Mock(),
        importers={"spotify": Mock(side_effect=RuntimeError(SECRET))},
        seed_spotify=Mock(), seed_takeout=Mock(), resolve_spotify=Mock(), now=lambda: 100.0,
    )
    hjob = importer.jobs.create(kind="history_import")
    hjob.parameters = {"source": "spotify"}
    with pytest.raises(RuntimeError):
        importer._process(hjob, "spotify", b"raw")
    assert SECRET not in (hjob.error or "")
    assert all(SECRET not in ev["text"] for ev in hjob.events)
    assert SECRET in caplog.text


def test_bridge_skip_playback_and_artist_start_sanitize_errors(store, monkeypatch, caplog):
    from yt_playlist.controllers.playback_commands import PlaybackCommands
    from yt_playlist.rec import artist_start

    caplog.set_level(logging.WARNING)

    # PlaybackCommands.play logs and returns {'ok': False} without raw error text
    bad_playlists = Mock()
    bad_playlists.get_playlists.side_effect = RuntimeError(SECRET)
    bad_playlists.get_playlist_by_provider_id.side_effect = RuntimeError(SECRET)
    cmds = PlaybackCommands(
        Mock(), Mock(), None, bad_playlists, Mock(), Mock(),
        radio=None, work=Mock(), now=lambda: 1.0, ops=Mock(),
        rating=Mock(), identity=Mock(), duration=Mock(), record_next=Mock(),
        paused=lambda: False, measure=Mock(),
        logger=logging.getLogger("test.playback"),
    )
    res = cmds.play("https://music.youtube.com/watch?v=abc&list=PL1", intent=1)
    assert res == {"ok": False}
    assert SECRET in caplog.text

    # /now-playing/next & /home/onboard/artists/* & WorkClosing/WorkBudgetExceeded in web/app.py
    store.accounts.upsert_account("main", None, True)
    app = create_app(store, lambda: {}, now_fn=lambda: 1000.0)

    @app.post("/_test-work-closing")
    def _closing():
        raise WorkClosing(SECRET)

    @app.post("/_test-work-budget")
    def _budget():
        raise WorkBudgetExceeded(SECRET)

    monkeypatch.setattr(artist_start.ArtistCatalog, "related", Mock(side_effect=artist_start.CatalogUnavailable(SECRET)))
    monkeypatch.setattr(artist_start.ArtistCatalog, "choose", Mock(side_effect=ValueError(SECRET)))
    with TestClient(app) as client:
        r_skip = client.post("/now-playing/next", content=b"{bad json", headers={"Content-Type": "application/json"})
        assert r_skip.status_code == 200 and r_skip.json() == {"ok": False}

        r_sug = client.get("/home/onboard/artists/suggestions")
        assert r_sug.status_code == 503 and SECRET not in r_sug.text

        r_sel = client.post("/home/onboard/artists/select", json={"browse_id": "UC12345678", "selected": True})
        assert r_sel.status_code == 422 and SECRET not in r_sel.text

        r_close = client.post("/_test-work-closing")
        assert r_close.status_code == 503 and SECRET not in r_close.text

        r_budget = client.post("/_test-work-budget")
        assert r_budget.status_code == 503 and SECRET not in r_budget.text


def test_previously_silent_exception_handlers_log_failures(store, monkeypatch, caplog):
    from yt_playlist.controllers.discovery_catalog import DiscoveryCatalog
    from yt_playlist.controllers.discovery_preparation import DiscoveryPreparation
    from yt_playlist.controllers.generated_playlists import GeneratedPlaylists
    from yt_playlist.controllers.listening_analytics import ListeningAnalytics
    from yt_playlist.library import executor
    from yt_playlist.controllers.youtube import playlist_deletion, undo
    from yt_playlist.rec import onboarding, road_trip_candidates

    caplog.set_level(logging.DEBUG)

    # 1. playlist_deletion._reconcile_failed_run
    bad_store = SimpleNamespace(actions=SimpleNamespace(get_action=Mock(side_effect=RuntimeError("reconcile-boom"))))
    playlist_deletion._reconcile_failed_run(bad_store, 7, {}, 100.0)
    assert "reconcile-boom" in caplog.text

    # 2. ListeningAnalytics._discard_pending
    repo = SimpleNamespace(discard_pending_files=Mock(side_effect=RuntimeError("discard-boom")))
    la = ListeningAnalytics(repo, SimpleNamespace(), read_file=Mock(), exists_file=Mock())
    la._discard_pending([(1, None)])
    assert "discard-boom" in caplog.text

    # 4. DiscoveryCatalog.albums & radio
    cat_logger = logging.getLogger("test.discovery.catalog")
    bad_client = SimpleNamespace(
        album_tracks=Mock(side_effect=RuntimeError("album-boom")),
        radio_tracks=Mock(side_effect=RuntimeError("radio-boom")),
    )
    dc = DiscoveryCatalog(
        catalog=lambda: bad_client, radio_client=lambda: bad_client,
        collection=Mock(),
        discovery=SimpleNamespace(
            discovered_source_tokens=lambda _: set(),
            get_discovered_albums=lambda: [{"browse_id": "MPREb_bad", "catalog_fetched": False}],
            fetched_albums=lambda _: set(),
            discovered_track_keys=lambda: set(),
        ),
        query=SimpleNamespace(library_keys=lambda: set()),
        tracks=Mock(),
        charts=SimpleNamespace(top_tracks=lambda _: [{"video_id": "vid1"}]),
        settings=SimpleNamespace(get_setting=lambda k, d="0": "1"),
        rebuild=Mock(), remember_album=Mock(), now=lambda: 100.0, logger=cat_logger,
    )
    assert dc.populate(100.0) == 0
    assert dc.radio(100.0) == 0
    assert "album-boom" in caplog.text and "radio-boom" in caplog.text

    # 5. DiscoveryPreparation.run artist scan failure
    prep_logger = logging.getLogger("test.discovery.prep")
    dp = DiscoveryPreparation(
        artists=SimpleNamespace(resolve=lambda a: a),
        collection=SimpleNamespace(saved_album_ids=lambda: set()),
        discovery=SimpleNamespace(
            artists_due_for_scan=lambda *a, **kw: [{"artist": "Broken Artist", "artist_id": 9}],
            mark_scanned=Mock(),
            upsert_discovered_artist=Mock(),
            prune_discovered=Mock(),
            prune_discovered_tracks=Mock(),
            interested_artists=lambda **kw: [],
            get_discovered_albums=lambda: [],
            delete_discovered_albums=lambda _: 0,
            prune_orphan_discovered_tracks=lambda **kw: 0,
        ),
        eligibility=SimpleNamespace(generated_track_keys=lambda: set()),
        history=SimpleNamespace(spotify_history_stats=lambda: {}),
        query=SimpleNamespace(owned_albums=lambda: set(), library_artists=lambda: set(), library_keys=lambda: set()),
        artist_info=Mock(side_effect=RuntimeError("scan-boom")),
        new_artists=lambda: [],
        populate=Mock(),
        radio=Mock(),
        parameter=lambda _: 5,
        logger=prep_logger,
    )
    dp.scan = Mock()
    dp.run(100.0)
    assert "scan-boom" in caplog.text

    # 6. road_trip_candidates._artist_page, _genre_songs, _resolve_durations
    rt_client = SimpleNamespace(
        search=Mock(side_effect=RuntimeError("rt-search-boom")),
        get_song=Mock(side_effect=RuntimeError("rt-song-boom")),
    )
    assert road_trip_candidates._artist_page(rt_client, "Artist") == (None, None)
    assert road_trip_candidates._genre_songs(rt_client, "Jazz") == []
    pool = [{"video_id": "v1", "title": "T", "artist": "A", "duration": None}]
    road_trip_candidates._resolve_durations(
        SimpleNamespace(tracks=SimpleNamespace(known_duration=lambda *_: None)),
        rt_client, pool,
    )
    assert "rt-search-boom" in caplog.text and "rt-song-boom" in caplog.text
    # WorkClosing propagates out of _genre_songs and _resolve_durations
    closing_client = SimpleNamespace(
        search=Mock(side_effect=WorkClosing("stop")),
        get_song=Mock(side_effect=WorkClosing("stop")),
    )
    with pytest.raises(WorkClosing):
        road_trip_candidates._genre_songs(closing_client, "Jazz")
    with pytest.raises(WorkClosing):
        road_trip_candidates._resolve_durations(
            SimpleNamespace(tracks=SimpleNamespace(known_duration=lambda *_: None)),
            closing_client, [{"video_id": "v1", "title": "T", "artist": "A", "duration": None}],
        )

    # 7. onboarding.radio_sample
    monkeypatch.setattr(onboarding, "_discovered_sample", Mock(side_effect=RuntimeError("onboard-disc-boom")))
    bad_home = SimpleNamespace(get_home=Mock(side_effect=RuntimeError("onboard-home-boom")))
    assert onboarding.radio_sample(store, bad_home, 100.0) == []
    assert "onboard-disc-boom" in caplog.text and "onboard-home-boom" in caplog.text
    monkeypatch.setattr(onboarding, "_discovered_sample", Mock(side_effect=WorkClosing("stop")))
    with pytest.raises(WorkClosing):
        onboarding.radio_sample(store, bad_home, 100.0)

    # 8. executor._remote_keys
    monkeypatch.setattr(executor, "read_playlist", Mock(side_effect=RuntimeError("remote-keys-boom")))
    assert executor._remote_keys(object(), "PL1") is None
    assert "remote-keys-boom" in caplog.text

    # 9. YouTube Undo marker recovery
    undo_client = SimpleNamespace(
        get_library_playlists=lambda limit=None: [{"playlistId": "PLX"}],
        get_playlist=Mock(side_effect=RuntimeError("undo-scan-boom")),
    )
    with pytest.raises(ValueError):
        undo.find_created(undo_client, "marker-1")
    assert "undo-scan-boom" in caplog.text


def test_setup_import_routes_log_unexpected_exceptions(store, monkeypatch, caplog):
    from yt_playlist.controllers.history_imports import HistoryImports

    store.accounts.upsert_account("Main", None, True)
    app = create_app(store, lambda: {}, now_fn=lambda: 1000.0)

    def boom_start(self, source, raw):
        raise RuntimeError(f"unexpected-{source}-boom")

    async def boom_run(self, source, raw):
        raise RuntimeError(f"unexpected-{source}-boom")

    monkeypatch.setattr(HistoryImports, "start", boom_start)
    monkeypatch.setattr(HistoryImports, "run", boom_run)
    spotify_payload = (
        b'[{"ts":"2026-01-01T00:00:00Z","ms_played":60000,'
        b'"master_metadata_track_name":"Song",'
        b'"master_metadata_album_artist_name":"Artist",'
        b'"spotify_track_uri":"spotify:track:1"}]'
    )
    caplog.set_level(logging.ERROR)
    with TestClient(app) as client:
        r1 = client.post("/import/spotify", files={"file": ("h.json", spotify_payload)})
        r2 = client.post("/import/takeout", files={"file": ("h.json", b"[]")})
        assert r1.status_code == 200 and "History import failed" in r1.text
        assert r2.status_code == 200 and "History import failed" in r2.text
        assert "unexpected-spotify-boom" not in r1.text
        assert "unexpected-takeout-boom" not in r2.text
    assert "unexpected-spotify-boom" in caplog.text
    assert "unexpected-takeout-boom" in caplog.text
