"""Album enrichment follows the displayed album tracklist."""
import threading

from fastapi.testclient import TestClient

from yt_playlist.providers import musicbrainz, waterfall
from yt_playlist.web.app import create_app
from tests.conftest import FakeClient


def _fold_album(store, bid="BID", n=4):
    """Fold an n-track, genre-less album into the library + register it as saved."""
    for i in range(n):
        store.tracks.upsert_track(f"v{i}", f"T{i}", "Art", "Greatest Hits", None, album_browse_id=bid)
    store.collection.replace_saved_albums([{"browse": bid, "title": "Greatest Hits", "artist": "Art",
                                 "year": "2001", "type": "Album", "thumbnail": None}])


def _pending(store, browse):
    return store.tracks.entries_for_waterfall(
        [t['track_id'] for t in store.charts.album_tracks_detail(browse) if t['track_id'] is not None])


def test_album_waterfall_fills_genres(store, monkeypatch, canonical_genre_matcher):
    _fold_album(store)
    pending = _pending(store, 'BID')
    assert len(pending) == 4
    monkeypatch.setattr(musicbrainz, "enrich_full",
                        lambda title, artist, *, recording_id=None, observations=None, credits=None:
                                (["rock"], "2001", None, [], []))

    waterfall.run_waterfall(store, pending, [{"name": "musicbrainz", "enabled": True}],
                            lambda ev: None)

    detail = store.charts.album_tracks_detail("BID")
    assert all(t["genre"] == "Rock" and t["year"] == "2001" for t in detail)
    # Genre/year completion still leaves audio and artwork work for this album.
    assert len(_pending(store, 'BID')) == 4
    for track in pending:
        store.enrichment.apply_provider_fields(track['id'], 'deezer', {'bpm': 120, 'energy': .5, 'danceability': .5})
        store.tracks.set_track_art(track['id'], 'https://example.com/cover.jpg')
    assert _pending(store, 'BID') == []


def test_album_page_renders_enrichable_table(store):
    iid = store.accounts.upsert_account("main", None, True)
    _fold_album(store)
    c = TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0),
                   base_url="http://127.0.0.1")
    html = c.get("/album?browse=BID").text                    # FakeClient has no get_album -> store fallback
    assert "Greatest Hits" in html and "Genre" in html        # enrichable view, not "unavailable"
    assert 'aria-label="Enrich"' in html                       # the single waterfall enrich icon


def test_album_enrich_endpoint_starts_job(store, monkeypatch):
    # Exercise job dispatch without leaving live provider requests running into later tests.
    started = threading.Event()
    pending_ids = []

    def enrich(store, pending, config, on_progress):
        pending_ids.extend(t["id"] for t in pending)
        started.set()

    monkeypatch.setattr(waterfall, "run_waterfall", enrich)
    iid = store.accounts.upsert_account("main", None, True)
    _fold_album(store)
    c = TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0),
                   base_url="http://127.0.0.1")
    r = c.post("/album/BID/enrich")
    assert r.status_code == 200 and "job_id" in r.json()
    assert started.wait(2)
    assert set(pending_ids) == {t['id'] for t in _pending(store, 'BID')}


def test_album_track_genre_edit(store):
    iid = store.accounts.upsert_account("main", None, True)
    _fold_album(store)
    c = TestClient(create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0),
                   base_url="http://127.0.0.1")
    r = c.post("/album/BID/track-genre", data={"video_id": "v0", "genre": "jazz"})
    assert r.status_code == 200 and "jazz" in r.text                 # re-rendered row carries it
    edited = [t for t in store.charts.album_tracks_detail("BID") if t["video_id"] == "v0"]
    assert len(edited) == 1 and edited[0]['genre'] == 'Jazz'


def test_album_folds_in_on_demand_when_saved(store):
    iid = store.accounts.upsert_account("main", None, True)
    store.collection.replace_saved_albums([{"browse": "BID", "title": "Kind of Blue", "artist": "Miles Davis",
                                 "year": "1959", "type": "Album", "thumbnail": None}])
    album = {"title": "Kind of Blue", "artists": [{"name": "Miles Davis"}], "thumbnails": [{"url": "t"}],
             "tracks": [{"title": "So What", "videoId": "v1", "artists": [{"name": "Miles Davis"}]}]}
    c = TestClient(create_app(store, lambda: {iid: FakeClient(albums={"BID": album})}, now_fn=lambda: 1.0),
                   base_url="http://127.0.0.1")

    assert store.charts.album_tracks_detail("BID") == []        # not folded in yet
    c.get("/album?browse=BID")                            # opening it folds the saved album's tracks in
    assert any(t["video_id"] == "v1" for t in store.charts.album_tracks_detail("BID"))


def test_enrich_done_event_preserves_outstanding_conflicts_for_album_and_playlist(store, monkeypatch):
    import json
    import subprocess
    from pathlib import Path

    iid = store.accounts.upsert_account("main", None, True)
    _fold_album(store, bid="BID_C", n=2)
    entries = [t["track_id"] for t in store.charts.album_tracks_detail("BID_C")]
    pl_id = store.playlists.upsert_playlist(iid, "PL_C", "Conflict Mix", 2, "h1", 1.0)
    store.playlists.set_playlist_tracks(pl_id, entries)
    store.enrichment.upsert_conflict(entries[0], "year", [
        {"provider": "musicbrainz", "value": "1997"},
        {"provider": "lastfm", "value": "2001"},
    ])

    def fake_waterfall(_store, pending, _config, on_progress):
        on_progress({"type": "done", "text": f"Checked {len(pending)} track(s).",
                     "total": len(pending), "remaining": 0, "conflicts": 0})
        return [t["id"] for t in pending]

    monkeypatch.setattr(waterfall, "run_waterfall", fake_waterfall)
    app = create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0, background_work=False)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        for url in ("/album/BID_C/enrich", f"/playlist/{pl_id}/enrich"):
            started = client.post(url)
            assert started.status_code == 200
            assert app.state.ctx.work.wait(5)
            job_id = started.json()["job_id"]
            stream = client.get(f"/playlist/enrich/events/{job_id}")
            assert stream.status_code == 200
            events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
            done_event = next(ev for ev in events if ev["type"] == "done")
            assert done_event["conflicts"] == 0
            assert done_event["outstanding_conflicts"] == 1
            assert done_event["text"] == "Checked 2 songs."

    # Verify enrichment-panel.js keeps conflictCount at outstanding_conflicts on done
    panel_js = Path(__file__).resolve().parents[1] / "src/yt_playlist/web/static/enrichment-panel.js"
    script = f"""
const fs = require('fs');
const vm = require('vm');
let listeners = {{}};
class FakeEventSource {{
  constructor(url) {{ this.url = url; FakeEventSource.last = this; }}
  close() {{}}
}}
const ctx = {{
  EventSource: FakeEventSource,
  CustomEvent: class {{ constructor(t, d) {{ this.type = t; this.detail = d; }} }},
  document: {{ body: {{ dispatchEvent() {{}} }}, querySelector() {{ return null; }} }},
  setTimeout, clearTimeout, console, Number, Math, JSON,
}};
vm.runInNewContext(fs.readFileSync({json.dumps(str(panel_js))}, 'utf8'), ctx);
const panel = ctx.enrichPanel(0, 0, '', '/album/BID_C', 1);
panel.listen(1, 'waterfall');
FakeEventSource.last.onmessage({{ data: JSON.stringify({{ type: 'done', total: 2, remaining: 0, conflicts: 0, outstanding_conflicts: 1 }}) }});
if (panel.conflictCount !== 1) throw new Error('Expected conflictCount=1, got ' + panel.conflictCount);
if (panel.status !== 'Checked 2 songs.') throw new Error('Unexpected status: ' + panel.status);
FakeEventSource.last.onmessage({{ data: JSON.stringify({{ type: 'done', total: 2, remaining: 0, conflicts: 0, outstanding_conflicts: 0 }}) }});
if (panel.conflictCount !== 0) throw new Error('Expected conflictCount=0 after resolution, got ' + panel.conflictCount);
panel.destroy();
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_enrich_events_stream_survives_concurrent_middleware_reader_release(file_backed_store, monkeypatch):
    """Concurrent DatabaseReadMiddleware reader.release() must not close active cursors in _with_row."""
    import json
    from yt_playlist.core import db_context

    store = file_backed_store
    iid = store.accounts.upsert_account("main", None, True)
    _fold_album(store, bid="BID_RACE", n=2)
    tracks = store.charts.album_tracks_detail("BID_RACE")
    entries = [t["track_id"] for t in tracks]
    pl_id = store.playlists.upsert_playlist(iid, "PL_RACE", "Race Mix", 2, "h1", 1.0)
    store.playlists.set_playlist_tracks(pl_id, entries)
    store.enrichment.upsert_conflict(entries[0], "year", [
        {"provider": "musicbrainz", "value": "1997"},
        {"provider": "lastfm", "value": "2001"},
    ])

    def fake_waterfall(_store, pending, _config, on_progress):
        for i, row in enumerate(pending, 1):
            on_progress({"type": "track", "i": i, "n": len(pending),
                         "track_id": row["id"], "video_id": row["video_id"]})
        on_progress({"type": "done", "text": f"Checked {len(pending)} track(s).",
                     "total": len(pending), "remaining": 0, "conflicts": 0})
        return [t["id"] for t in pending]

    monkeypatch.setattr(waterfall, "run_waterfall", fake_waterfall)

    # Capture the outer HTTP RequestRead created by DatabaseReadMiddleware so we can
    # deterministically invoke outer.release() right in the middle of an active cursor
    # inside _with_row (mirroring BaseHTTPMiddleware flushing http.response.start/body).
    outer_scopes = []
    orig_entered = db_context.RequestRead.entered

    from contextlib import contextmanager

    @contextmanager
    def tracked_entered(self):
        is_outer = db_context._REQUEST_READ.get() is None
        if is_outer:
            outer_scopes.append(self)
        with orig_entered(self) as scope:
            yield scope

    monkeypatch.setattr(db_context.RequestRead, "entered", tracked_entered)

    # Trigger outer.release() mid-query during album_tracks_detail and conflict_count_for_playlist
    # while the SSE stream request is active.
    charts_repo_cls = type(store.charts.repository)
    reports_repo_cls = type(store.enrichment_reports.repository)
    orig_album_tracks = charts_repo_cls.album_tracks_detail
    orig_playlist_conflicts = reports_repo_cls.conflict_count_for_playlist
    releases_during_query = []
    streaming = [False]

    def album_tracks_with_flush(self, album_browse_id):
        # When called inside the SSE stream's isolated RequestRead, open an active cursor,
        # flush the outer HTTP RequestRead mid-query, then continue reading through our cursor.
        current_scope = db_context._REQUEST_READ.get()
        if streaming[0] and current_scope is not None and outer_scopes:
            assert current_scope is not outer_scopes[-1]
            cursor = self.conn.execute("SELECT id FROM albums LIMIT 1")
            outer_scopes[-1].release()
            releases_during_query.append("album")
            cursor.fetchall()
        return orig_album_tracks(self, album_browse_id)

    def playlist_conflicts_with_flush(self, pid):
        current_scope = db_context._REQUEST_READ.get()
        if streaming[0] and current_scope is not None and outer_scopes:
            assert current_scope is not outer_scopes[-1]
            cursor = self.conn.execute("SELECT id FROM playlists WHERE id=?", (pid,))
            outer_scopes[-1].release()
            releases_during_query.append("playlist")
            cursor.fetchall()
        return orig_playlist_conflicts(self, pid)

    monkeypatch.setattr(charts_repo_cls, "album_tracks_detail", album_tracks_with_flush)
    monkeypatch.setattr(reports_repo_cls, "conflict_count_for_playlist", playlist_conflicts_with_flush)

    app = create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0, background_work=False)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        for url in ("/album/BID_RACE/enrich", f"/playlist/{pl_id}/enrich"):
            started = client.post(url)
            assert started.status_code == 200
            assert app.state.ctx.work.wait(5)
            job_id = started.json()["job_id"]
            streaming[0] = True
            try:
                stream = client.get(f"/playlist/enrich/events/{job_id}")
            finally:
                streaming[0] = False
            assert stream.status_code == 200
            events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
            track_events = [ev for ev in events if ev["type"] == "track"]
            done_event = next(ev for ev in events if ev["type"] == "done")
            assert len(track_events) == 2
            assert all(ev.get("row_html") for ev in track_events)
            assert done_event["conflicts"] == 0
            assert done_event["outstanding_conflicts"] == 1
    assert "album" in releases_during_query and "playlist" in releases_during_query
