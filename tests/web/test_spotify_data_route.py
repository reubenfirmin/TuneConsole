from contextlib import ExitStack, contextmanager
import io
import json
import re
import threading
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient, _track
from tests.home_fixture_support import home_page_bytecode, without_metadata_providers
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, mock_snapshot_coordinator,
    native_sql_calls, reuse_reporting_reader, without_query_timing,
)
from yt_playlist.rec import rec_params, transient
from yt_playlist.web.app import create_app
from yt_playlist.core.worker_coordinator import BACKGROUND


@pytest.fixture(scope='module')
def _pristine_current_schema(request):
    # Import/matching/report consumers use Techno history and the House menu
    # supplied by their dashboard fixture. Taxonomy/admission have other owners.
    with bounded_consumer_schema((('techno', 'Techno'), ('house', 'House')),
                                 snapshot_guards=getattr(request, 'param', True)) as schema:
        yield schema


@pytest.fixture
def store(tmp_path, _pristine_current_schema, monkeypatch):
    guarded = bool(getattr(_pristine_current_schema, '_revision_script', None))
    with _file_consumer_store(tmp_path, _pristine_current_schema, snapshot_guards=guarded) as database:
        # Sequential selection/confirmation consumes an uncontended coordinator.
        # Import races elsewhere in this module retain actual revision guards.
        readers = reuse_reporting_reader if guarded else mock_snapshot_coordinator
        with readers(database, monkeypatch):
            yield database


@pytest.fixture(autouse=True)
def spotify_routes(monkeypatch, home_page_bytecode, without_metadata_providers):
    from fastapi import APIRouter
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, home, setup

    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [module.build(ctx)
        for module in (app_update, audio_vibes, home, setup)])
    monkeypatch.setattr("yt_playlist.providers.spotify.track_metadata", lambda uri: None)
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())
    monkeypatch.setattr(webapp, '_install_idle_shutdown', lambda *args: None)
    templates = webapp.Jinja2Templates

    def compiled_templates(*args, **kwargs):
        result = templates(*args, **kwargs)
        result.env.bytecode_cache = home_page_bytecode
        return result

    monkeypatch.setattr(webapp, 'Jinja2Templates', compiled_templates)


def _payload():
    row = {"ts": "2024-01-01T10:00:00Z", "master_metadata_track_name": "Song",
           "master_metadata_album_artist_name": "Artist", "spotify_track_uri": "spotify:track:x",
           "ms_played": 180000}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("Spotify Extended Streaming History/Streaming_History_Audio_2024.json",
                         json.dumps([row]))
    return out.getvalue()


def _library_payload():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("Spotify Account Data/Playlist1.json", json.dumps({"playlists": [{
            "name": "Imported mix", "items": [{"track": {
                "trackName": "Song", "artistName": "Artist", "albumName": "Album",
                "trackUri": "spotify:track:one"}}, {"track": {
                "trackName": "Missing song", "artistName": "Missing artist",
                "albumName": "Missing record", "trackUri": "spotify:track:missing"}}]}]}))
        archive.writestr("Spotify Account Data/YourLibrary.json", json.dumps({"albums": [{
            "artist": "Missing artist", "album": "Missing album",
            "uri": "spotify:album:missingalbum"}]}))
    return out.getvalue()


@contextmanager
def _managed_clients():
    with ExitStack() as resources:
        def open_client(*args, **kwargs):
            kwargs.setdefault('base_url', 'http://127.0.0.1:8123')
            client = TestClient(*args, **kwargs)
            resources.callback(client.close)
            return resources.enter_context(client)
        yield open_client


@pytest.fixture
def spotify_clients(store):
    # Depend on Store so lifespan shutdown drains its work before Store teardown,
    # including when an assertion in the test body fails.
    with _managed_clients() as open_client:
        yield open_client


def _client(store, spotify_clients):
    store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("yt", "Song", "Artist", None, 180)
    return spotify_clients(create_app(store, lambda: {}, now_fn=lambda: 1000.0),
                           base_url="http://127.0.0.1:8123")


def _wait_for_library_job(web, timeout=30.0, *, deferred=False):
    ctx = web.app.state.ctx
    deadline = time.monotonic() + timeout
    # Admission happens before the worker starts. Wait for its completion signal
    # without repeatedly competing with its progress writes for the Store lock.
    assert ctx.work.wait(timeout), (
        f"Spotify library work did not finish: active={ctx.work.active}, "
        f"import_locked={ctx.spotify_import_lock.locked()}")
    assert ctx.store._lock.acquire(timeout=max(0, deadline - time.monotonic())), (
        "Could not read the settled Spotify library job before the deadline")
    try:
        raw = ctx.store.settings.get_setting("spotify_library_import_job")
    finally:
        ctx.store._lock.release()
    job = json.loads(raw) if raw else None
    assert job and (job["status"] == 'queued' if deferred else job["status"] not in ("queued", "running")), (
        f"Spotify library worker stopped without a finished job: {job}")
    assert not ctx.spotify_import_lock.locked()
    return job


def _select_library(web, payload=None):
    response = web.post("/import/spotify-library", files={
        "file": ("spotify-account-data.zip", payload or _library_payload(), "application/zip")})
    assert response.status_code == 200
    return re.search(r'name="selection_token" value="([^"]+)"', response.text)[1], response


def _import_library(web, store, identity, *, payload=None, indices=(0,), albums=True, deferred=False):
    token, _ = _select_library(web, payload)
    response = web.post("/import/spotify-library/start", data={
        "selection_token": token, "identity_id": str(identity),
        "playlist_index": [str(index) for index in indices],
        "include_albums": "on" if albums else ""})
    assert response.status_code == 200
    assert 'Your Spotify import is underway' in response.text and 'hx-get' not in response.text
    job = _wait_for_library_job(web, deferred=deferred)
    assert job["status"] == ("queued" if deferred else "done"), job
    return job


def test_setup_offers_local_export_import_without_oauth(store, spotify_clients):
    body = _client(store, spotify_clients).get("/setup?tab=import").text
    assert 'aria-label="Imports"' in body and "Import from" in body
    assert "Import Spotify listening history" in body
    assert "Extended streaming history" in body
    assert "Account data" in body
    assert "Import Spotify playlists and albums" in body
    assert "This can take several days" in body
    assert "Playlist1.json" in body and "YourLibrary.json" in body
    assert 'hx-post="/import/spotify-library"' in body
    assert 'hx-post="/import/spotify"' in body
    assert "Client ID" not in body and "/spotify/connect" not in body


def _finish_spotify_history(client, files):
    response = client.post("/import/spotify", files=files)
    assert response.status_code == 200
    assert response.headers.get("HX-Retarget") == "#spotify-import-block"
    assert 'Your Spotify import is underway' in response.text
    assert 'hx-get' not in response.text and 'spinner' not in response.text
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        polled = client.get("/import/spotify/status")
        if polled.status_code == 200 and "Spotify import complete" in polled.text:
            return polled
        time.sleep(0.01)
    raise AssertionError("Spotify history import did not finish in time")


def test_file_import_adds_history_and_replaces_form_with_report(store, spotify_clients):
    client = _client(store, spotify_clients)
    response = _finish_spotify_history(client, {
        "file": ("my_spotify_data.zip", _payload(), "application/zip")})
    assert "Spotify import complete" in response.text
    assert store.settings.get_setting("spotify_imported_at") == "1000.0"
    summary = client.get('/setup/import-summary')
    assert summary.status_code == 200
    assert re.search(r'<td>\s*1\s*</td>', summary.text)
    assert 'matched play' not in summary.text


def test_previous_imports_show_comparable_matched_counts_without_inventing_artists(store, spotify_clients):
    client = _client(store, spotify_clients)
    iid = store.accounts.get_accounts()[0].id
    event = ('shared', None, 1700000000)
    store.history.import_listening_events(iid, [event], source='spotify_export')
    store.history.import_listening_events(iid, [event], source='takeout')
    store.settings.set_setting('spotify_imported_at', '1700000000')
    store.settings.set_setting('takeout_imported_at', '1700000000')
    summary = client.get('/setup/import-summary').text
    assert len(re.findall(r'<td>\s*1\s*</td>', summary)) == 2
    assert 'matched play' not in summary
    assert '<th scope="col">Last import</th>' in summary
    assert summary.count('2023-11-14') == 2
    assert 'artists added to Discovery' not in summary


@pytest.mark.parametrize('stats,expected', [
    ({'events': 12}, '&mdash;'),
    ({'events': 12, 'artists': None}, '&mdash;'),
    ({'events': 12, 'artists': 0}, '0'),
    ({'events': 12, 'artists': 1234}, '1,234'),
], ids=['older-backend', 'unavailable', 'known-zero', 'known-count'])
def test_import_summary_handles_absent_artist_count_without_hiding_zero(
        store, spotify_clients, monkeypatch, stats, expected):
    client = _client(store, spotify_clients)
    monkeypatch.setattr(store.history, 'takeout_history_stats', lambda: stats)
    response = client.get('/setup/import-summary')
    assert response.status_code == 200
    row = re.search(r'<th scope="row">YouTube listening history</th>(.*?)</tr>', response.text, re.S)
    cells = re.findall(r'<td[^>]*>(.*?)</td>', row.group(1), re.S)
    assert cells[0].strip() == '12'
    assert re.sub(r'<[^>]+>', '', cells[1]).strip() == expected


@pytest.mark.parametrize('_pristine_current_schema', [False], indirect=True, ids=['uncontended'])
@pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')
def test_history_import_updates_recent_taste_and_preserves_saved_preferences(store, monkeypatch, spotify_clients):
    now = 1704103200.0  # The export's timestamp, so its play participates in recent taste.
    store.accounts.upsert_account('main', None, True)
    tid = store.tracks.upsert_track('yt', 'Song', 'Artist', None, 180)
    store.tracks.set_track_genre(tid, 'Techno')
    rec_params.set_param(store, 'source_w_play', 1.0)
    app = create_app(store, lambda: {}, now_fn=lambda: now, background_work=False)
    from fastapi.responses import HTMLResponse

    render = app.state.ctx.templates.TemplateResponse

    def template_response(request, name, context, **kwargs):
        # Keep the Home route and context builds. Import reports retain their
        # actual rendering and response-text assertions.
        if name == 'home.html':
            return HTMLResponse('Home')
        return render(request, name, context, **kwargs)

    monkeypatch.setattr(app.state.ctx.templates, 'TemplateResponse', template_response)
    refreshes = []
    monkeypatch.setattr(app.state.ctx.rec_worker, '_schedule', lambda **kw: refreshes.append(kw))
    client = spotify_clients(app, base_url='http://127.0.0.1:8123')

    # Choosing a file alone is sufficient; no additional permission or certification fields.
    response = _finish_spotify_history(client, {
        'file': ('history.zip', _payload(), 'application/zip')})
    assert response.status_code == 200 and 'Spotify import complete' in response.text
    assert refreshes == []
    recent_leans = transient.play_facet_leans(store, now)
    assert recent_leans
    assert client.get('/').status_code == 200
    assert store.rec_model.get_weights(now=now) == {}

    store.rec_model.set_weight('genre:techno', 1.5, now=now)
    weights = store.rec_model.get_weights(now=now)
    assert weights['genre:techno'] == 1.5

    _finish_spotify_history(client, {'file': ('history.zip', _payload(), 'application/zip')})
    assert client.get('/').status_code == 200
    assert store.history.spotify_history_stats()['events'] == 1
    assert transient.play_facet_leans(store, now) == recent_leans
    assert store.rec_model.get_weights(now=now) == weights
    assert refreshes == []

    assert client.post('/import/spotify/remove').status_code == 404
    assert refreshes == []
    assert transient.play_facet_leans(store, now) == recent_leans
    assert store.rec_model.get_weights(now=now) == weights


def test_unreadable_file_keeps_form_for_retry(store, spotify_clients):
    response = _client(store, spotify_clients).post("/import/spotify", files={
        "file": ("wrong.zip", b"not a spotify export", "application/zip")})
    assert response.status_code == 200
    assert "Could not find Spotify Extended Streaming History" in response.text
    assert "HX-Retarget" not in response.headers


def test_history_removal_is_unavailable_after_import_and_on_reload(store, spotify_clients):
    client = _client(store, spotify_clients)
    response = _finish_spotify_history(client, {'file':('history.zip',_payload(),'application/zip')})
    assert 'Remove Spotify history' not in response.text
    assert 'Remove Spotify history' not in client.get('/setup?tab=import').text
    assert client.post('/import/spotify/remove').status_code == 404
    assert store.history.spotify_history_stats()['events'] == 1


def test_report_explains_quality_filters_without_exposing_private_fields(store, spotify_clients):
    client = _client(store, spotify_clients)
    rows = [dict(ts='2024-01-01T10:00:00Z',master_metadata_track_name='Song',
                 master_metadata_album_artist_name='Artist',spotify_track_uri='spotify:track:x',
                 ms_played=180000,ip_addr='PRIVATE_SENTINEL')]
    rows.extend([{**rows[0], 'ms_played':0},
                 {**rows[0], 'spotify_track_uri':'spotify:track:short','ms_played':1000},
                 {**rows[0], 'spotify_track_uri':'spotify:track:private','incognito_mode':True}])
    response = _finish_spotify_history(client, {'file':('audio.json',json.dumps(rows),'application/json')})
    assert '1 duplicate entries' in response.text
    assert '1 listens under 30 seconds' in response.text
    assert '1 private-session listens' in response.text
    assert 'PRIVATE_SENTINEL' not in response.text
    assert 'PRIVATE_SENTINEL' not in '\n'.join(store.conn.iterdump())



def test_select_then_import_saves_actual_results_and_original_failures(store, spotify_clients):
    iid = store.accounts.upsert_account("main", None, True)
    song = _track("yt-song", "Song", "Artist")
    remote = FakeClient(search_results=[song], catalog={"yt-song": song})
    web = spotify_clients(create_app(store, lambda: {iid: remote}, now_fn=lambda: 1000,
                                    background_work=False))
    token, selected = _select_library(web)
    assert "Choose what to import" in selected.text
    assert remote.created == [] and store.playlists.get_playlists() == []
    response = web.post("/import/spotify-library/start", data={
        "selection_token": token, "identity_id": iid, "playlist_index": "0", "include_albums": "on"})
    assert response.status_code == 200
    job = _wait_for_library_job(web)
    assert job["status"] == "done" and job["report"]["tracks_imported"] == 1
    assert not remote.added and not remote.created
    assert store.playlists.get_playlists()[0].track_count == 1
    report = web.get("/import/spotify-library/report")
    assert "Spotify import results" in report.text
    assert "Imported mix" in report.text and "Missing album" in report.text
    assert 'Missing song' in report.text
    assert 'Open playlist organizer' not in report.text
    assert 'href="/import/spotify-library/unimported.csv"' not in report.text
    assert 'Delete this report' not in report.text and 'Import another file' not in report.text
    download = web.get("/import/spotify-library/unimported.csv")
    assert "Missing song" in download.text and "Missing artist" in download.text
    assert "Missing album" in download.text
    assert "https://open.spotify.com/track/missing" in download.text
    assert "attachment;" in download.headers["content-disposition"]
    assert job["report"]["details"]["unmatched_tracks"][0]["title"] == "Missing song"
    assert web.post("/import/spotify-library/dismiss").status_code == 200
    assert web.get("/import/spotify-library/report").status_code == 200


def test_matching_is_background_and_single_use(store, spotify_clients):
    from yt_playlist.composition.spotify_transfer_composition import commands

    iid = store.accounts.upsert_account("main", None, True)
    entered, release = threading.Event(), threading.Event()
    song = _track("yt-song", "Song", "Artist")

    class HeldClient(FakeClient):
        def search(self, query, filter="songs", *, ignore_spelling=False):
            entered.set()
            assert release.wait(5)
            return super().search(query, filter, ignore_spelling=ignore_spelling)

    remote = HeldClient(search_results=[song], catalog={"yt-song": song})
    web = spotify_clients(create_app(store, lambda: {iid: remote}, background_work=False))
    token, _ = _select_library(web)
    data = {"selection_token": token, "identity_id": iid, "playlist_index": "0"}
    ctx = web.app.state.ctx
    try:
        assert web.post("/import/spotify-library/start", data=data).status_code == 200
        assert entered.wait(2)
        assert commands(ctx).reports.running
        assert "spotify_transfer" in ctx.work.active
        assert remote.created == []
        assert web.post("/import/spotify-library/delete-report", follow_redirects=False).status_code == 409
        assert web.post("/import/spotify-library/start", data=data).status_code == 410
    finally:
        release.set()
    assert _wait_for_library_job(web)["status"] == "done"
    assert not commands(ctx).reports.running
    assert not remote.created and len(store.playlists.get_playlists()) == 1


def test_destination_and_selection_bind_import(store, spotify_clients):
    from tests.test_spotify_library_import import _playlists_zip
    first = store.accounts.upsert_account("First", None, True)
    second = store.accounts.upsert_account("Destination", None, False)
    song = _track("yt-One", "One", "Artist")
    a, b = FakeClient(), FakeClient(search_results=[song], catalog={"yt-One": song})
    web = spotify_clients(create_app(store, lambda: {first: a, second: b}, background_work=False))
    job = _import_library(web, store, second, payload=_playlists_zip(
        ("Excluded", ["One"]), ("Selected", ["One"])), indices=(1,), albums=False)
    assert job["report"]["playlists_found"] == 1
    assert not a.created and not b.created
    from tests.test_playlist_mirroring import settle_mirror
    playlist, = store.playlists.get_playlists()
    assert settle_mirror(store.youtube, playlist.id, {first: a, second: b}) == 'confirmed'
    assert a.created == [] and b.created[0][1] == "Selected"
    assert store.playlists.get_playlists()[0].account_id == second


def test_bad_selection_and_disconnection_do_not_consume_input(store, spotify_clients):
    iid = store.accounts.upsert_account("main", None, True)
    song = _track("yt", "Song", "Artist")
    remote = FakeClient(search_results=[song], catalog={"yt": song})
    connected = {iid: remote}
    web = spotify_clients(create_app(store, lambda: connected, background_work=False))
    token, _ = _select_library(web)
    data = {"selection_token": token, "identity_id": iid}
    for value in ("-1", "1", "garbage"):
        assert web.post("/import/spotify-library/start", data={**data, "playlist_index": value}).status_code == 400
    assert web.post("/import/spotify-library/start", data=data).status_code == 400
    connected.clear()
    assert web.post("/import/spotify-library/start", data={**data, "playlist_index": "0"}).status_code == 409
    connected[iid] = remote
    assert web.post("/import/spotify-library/start", data={**data, "playlist_index": "0"}).status_code == 200
    assert _wait_for_library_job(web)["status"] == "done"


def test_selection_expires_without_writes(store, spotify_clients):
    iid = store.accounts.upsert_account("main", None, True)
    remote, clock = FakeClient(), [1000]
    web = spotify_clients(create_app(store, lambda: {iid: remote}, now_fn=lambda: clock[0],
                                    background_work=False))
    token, _ = _select_library(web)
    clock[0] += 7201
    assert web.post("/import/spotify-library/start", data={
        "selection_token": token, "identity_id": iid, "playlist_index": "0"}).status_code == 410
    assert remote.created == []


def test_completed_report_survives_restart_and_deletion_keeps_receipts(store):
    iid = store.accounts.upsert_account("Destination", None, True)
    song = _track("chosen", "Song", "Artist")
    remote = FakeClient(search_results=[song], catalog={"chosen": song})

    def app():
        return create_app(store, lambda: {iid: remote}, now_fn=lambda: 1000, background_work=False)

    with TestClient(app(), base_url='http://127.0.0.1:8123') as web:
        assert _import_library(web, store, iid, albums=False)["report"]["tracks_imported"] == 1
    with TestClient(app(), base_url='http://127.0.0.1:8123') as web:
        assert "Imported mix" in web.get("/import/spotify-library/report").text
        assert "Missing song" in web.get("/import/spotify-library/unimported.csv").text
        assert web.post("/import/spotify-library/delete-report", follow_redirects=False).status_code == 303
        assert store.settings.spotify_import_job() is None
        assert _import_library(web, store, iid, albums=False)["report"]["tracks_imported"] == 0
        assert not remote.created and len(store.playlists.get_playlists()) == 1


def test_import_supplies_library_and_curated_evidence_without_sync(store, spotify_clients):
    from tests.test_spotify_library_import import SongClient, _playlists_zip
    iid = store.accounts.upsert_account("Destination", None, True)
    remote = SongClient()
    outside = store.tracks.upsert_track("outside", "Outside", "Other artist", library=False)
    outside_key = store.tracks.catalog_subject(outside)["identity_key"]
    web = spotify_clients(create_app(store, lambda: {iid: remote}, now_fn=lambda: 1000,
                                    background_work=False))
    assert store.rec_evidence.eligible_keys() == set()
    _import_library(web, store, iid, payload=_playlists_zip(("Saved together", ["One", "Two"])), albums=False)
    keys = {key for _, key in store.rec_evidence.repository.playlist_memberships()}
    assert len(keys) == 2 and outside_key not in keys
    assert store.rec_evidence.eligible_keys() == keys
    assert keys in [set(basket) for basket in store.rec_evidence.rec_baskets()]
    assert store.history.spotify_history_stats()["events"] == 0
    assert store.settings.get_setting("last_sync_at") is None


def test_transfer_failure_keeps_other_results_and_failed_names(store, spotify_clients, monkeypatch):
    save = store.playlists.save_import_selection

    def broken_first(title, *args, **kwargs):
        if title == "Broken":
            raise RuntimeError("Controlled local failure")
        return save(title, *args, **kwargs)

    monkeypatch.setattr(store.playlists, 'save_import_selection', broken_first)

    from tests.test_spotify_library_import import _playlists_zip
    iid = store.accounts.upsert_account("main", None, True)
    song = _track("yt-One", "One", "Artist")
    remote = FakeClient(search_results=[song], catalog={"yt-One": song})
    web = spotify_clients(create_app(store, lambda: {iid: remote}, background_work=False))
    job = _import_library(web, store, iid, payload=_playlists_zip(
        ("Broken", ["One"]), ("Good", ["One"])), indices=(0, 1), albums=False, deferred=True)
    assert job["report"]["playlists_failed"] == job["report"]["playlists_imported"] == 1
    assert web.get("/import/spotify-library/report", follow_redirects=False).status_code == 303
    assert job['report']['details']['playlists'][0]['name'] == 'Broken'
    assert 'Queued' in web.get('/setup/import-summary').text
    assert store.playlists.get_playlists()[0].title == "Good" and not remote.created


@pytest.mark.parametrize('missing', [False, True])
def test_report_ready_before_background_transfer_without_replaying_writes(
        store, spotify_clients, missing):
    from tests.test_playlist_mirroring import settle_mirror
    from tests.test_spotify_library_import import _playlists_zip

    class LostCreate(FakeClient):
        fail_create = True

        def create_playlist(self, title, description):
            pid = super().create_playlist(title, description)
            if self.fail_create:
                self.fail_create = False
                raise TimeoutError('create receipt lost')
            return pid

    iid = store.accounts.upsert_account('Main', None, True)
    song = _track('yt-One', 'One', 'Artist')
    remote = LostCreate(search_results=[song], catalog={'yt-One': song})
    web = spotify_clients(create_app(store, lambda: {iid: remote}, background_work=False))
    titles = ['One', 'One'] + (['Missing'] if missing else [])
    job = _import_library(web, store, iid, payload=_playlists_zip(('Lagged', titles)), albums=False)
    assert job['status'] == 'done' and not remote.created
    assert job['report']['tracks_imported'] == 2 and job['report']['tracks_unmatched'] == int(missing)
    assert web.get('/import/spotify-library/report', follow_redirects=False).status_code == 200
    playlist, = store.playlists.get_playlists()
    with pytest.raises(TimeoutError, match='create receipt lost'):
        settle_mirror(store.youtube, playlist.id, {iid: remote})
    writes = list(remote.created), list(remote.added)
    # The report is final even while the mirror is waiting to find its creation.
    reopened = spotify_clients(create_app(store, lambda: {iid: remote}, background_work=False))
    reopened.app.state.ctx.work.coordinator.call(lambda: None, priority=BACKGROUND)
    assert _wait_for_library_job(reopened)['status'] == 'done'
    sheet = reopened.get('/import/spotify-library/unimported.csv').text
    assert 'Playlist transfer unfinished' not in sheet
    assert ('Missing' in sheet) == missing
    assert 'One' not in sheet
    page = reopened.get('/import/spotify-library/report').text
    assert 'Lagged' in page and ('Missing' in page) == missing
    assert (list(remote.created), list(remote.added)) == writes
    assert store.settings.spotify_import_job()['report']['tracks_unmatched'] == int(missing)
    assert store.settings.spotify_import_job()['report']['tracks_imported'] == 2
    assert settle_mirror(store.youtube, playlist.id, {iid: remote}) == 'confirmed'
    assert len(remote.created) == 1


def test_spotify_restart_after_playlist_save_before_report_checkpoint(store):
    from tests.test_spotify_library_import import SongClient, _playlists_zip
    from yt_playlist.library.spotify_library import (
        import_spotify_library, load_spotify_library, prepare_spotify_library,
    )

    account = store.accounts.upsert_account('Main', None, True)
    client = SongClient()
    mix = ('Two insertions', [f'Song {i}' for i in range(27)])
    original = _playlists_zip(mix)
    prepared = prepare_spotify_library(load_spotify_library(original), client)
    for index in (7, 10):
        prepared['playlists'][0]['resolution'][index].update(status='unmatched', match=None)
    assert import_spotify_library(store, original, client, account, 100, prepared=prepared)['tracks_imported'] == 25
    raw = _playlists_zip(mix, mix)

    def app():
        return create_app(store, lambda: {account: client}, now_fn=lambda: 101, background_work=False)

    with _managed_clients() as open_client:
        first = _import_library(open_client(app()), store, account, payload=raw, indices=(0, 1), albums=False)
        assert first['report']['tracks_imported'] == 2
    playlist, = store.playlists.get_playlists()
    entries = store.playlists.device_playlist(playlist.id)['entries']
    assert len(entries) == 27

    for _ in range(2):
        # An abrupt exit can leave the job at its initial checkpoint even
        # though both the playlist and its receipt have reached disk.
        job = store.settings.spotify_import_job()
        job.pop('report')
        job.pop('finished_at')
        store.settings.save_spotify_import_job(dict(job, status='running'))
        with _managed_clients() as open_client:
            web = open_client(app())
            web.app.state.ctx.work.coordinator.call(lambda: None, priority=BACKGROUND)
            report = _wait_for_library_job(web)['report']
            assert [row['tracks_added'] for row in report['details']['playlists']] == [2, 0]
            assert report['tracks_imported'] == 2 and report['playlists_imported'] == 1
    with _managed_clients() as open_client:
        fresh = _import_library(open_client(app()), store, account, payload=raw, indices=(0, 1), albums=False)
        assert fresh['report']['tracks_imported'] == 0
    assert store.playlists.device_playlist(playlist.id)['entries'] == entries


def test_queued_spotify_import_finishes_with_27_local_songs_and_an_interrupted_mirror(
        store, spotify_clients, monkeypatch):
    from tests.test_playlist_mirroring import settle_mirror
    from tests.test_spotify_library_import import SongClient, _playlists_zip
    from yt_playlist.library.spotify_library import (
        import_spotify_library, load_spotify_library, prepare_spotify_library,
    )

    account = store.accounts.upsert_account('Main', None, True)
    titles = [f'Song {i}' for i in range(27)]
    raw = _playlists_zip(('Two insertions', titles))
    client = SongClient()
    prepared = prepare_spotify_library(load_spotify_library(raw), client)
    for index in (7, 10):
        prepared['playlists'][0]['resolution'][index].update(status='unmatched', match=None)
    assert import_spotify_library(store, raw, client, account, 100, prepared=prepared)['tracks_imported'] == 25
    playlist, = store.playlists.get_playlists()
    assert settle_mirror(store.youtube, playlist.id, {account: client}) == 'confirmed'
    remote = client.created[0][0]
    assert import_spotify_library(store, raw, client, account, 101)['tracks_imported'] == 2
    # Reproduce an interrupted import saved before local completion was sufficient.
    state = store.youtube.mirror_state(playlist.id)
    assert store.youtube.repository.set_mirror_attempt(playlist.id, state['local_revision'],
        {'kind': 'conflict', 'reason': 'interrupted_update', 'observed_at': 102})
    (key, receipt), = store.settings.spotify_transfer_receipts(account).items()
    receipt.update(complete=False, order_verified=False, pending_slots=[7, 10],
                   ytm_playlist_id=remote, last_run_added=0)
    store.settings.save_spotify_transfer(account, key, receipt)
    store.settings.save_spotify_import_job({
        'status': 'queued', 'account_id': account, 'source': load_spotify_library(raw),
        'report': {'details': {'playlists': [{
            'name': playlist.title, 'status': 'failed', 'reason': 'transfer_failed', 'tracks_found': 27,
            'tracks_added': 25, 'pending_additions': 2, 'tracks_unmatched': 2}],
            'unmatched_tracks': [{'title': titles[i], 'reason': 'transfer_failed'} for i in (7, 10)],
            'albums': []}}})
    monkeypatch.setattr(client, 'get_playlist', lambda *a, **kw: pytest.fail('import read the mirror'))
    web = spotify_clients(create_app(store, lambda: {account: client}, background_work=False))
    web.app.state.ctx.work.coordinator.call(lambda: None, priority=BACKGROUND)
    job = _wait_for_library_job(web)
    assert job['status'] == 'done'
    assert job['report']['tracks_imported'] == 27 and job['report']['tracks_unmatched'] == 0
    assert not job['report']['details']['unmatched_tracks']
    assert web.get('/import/spotify-library/report').status_code == 200
    assert [item['primary_video_id'] for item in store.playlists.device_playlist(playlist.id)['entries']] == [
        'yt-' + title for title in titles]
    assert len(client._tracks[remote]) == 25 and len(client.created) == 1
    assert store.youtube.mirror_state(playlist.id)['mirror_attempt']['reason'] == 'interrupted_update'
    assert import_spotify_library(store, raw, client, account, 103)['playlists_skipped'] == 1


def test_interrupted_import_keeps_input_without_reupload(store, spotify_clients):
    from yt_playlist.library.spotify_library import load_spotify_library
    iid = store.accounts.upsert_account("main", None, True)
    store.settings.save_spotify_import_job({
        "status": "running", "account_id": iid, "source": load_spotify_library(_library_payload())})
    web = spotify_clients(create_app(store, lambda: {iid: FakeClient()}, background_work=False))
    web.app.state.ctx.work.coordinator.call(lambda: None, priority=BACKGROUND)
    assert _wait_for_library_job(web)["status"] == "done"


def test_spotify_library_selection_uses_singular_track_for_one_song_playlist(store, spotify_clients):
    iid = store.accounts.upsert_account("main", None, True)
    store.settings.save_spotify_import_job({
        "status": "error",
        "account_id": iid,
        "source": {
            "playlists": [
                {"name": "Skip choice", "tracks": [{"title": "Solo", "artist": "Artist", "album": "", "uri": ""}]},
                {"name": "Two choice", "tracks": [
                    {"title": "One", "artist": "Artist", "album": "", "uri": ""},
                    {"title": "Two", "artist": "Artist", "album": "", "uri": ""},
                ]},
            ],
            "albums": [],
        },
    })
    web = spotify_clients(create_app(store, lambda: {iid: FakeClient()}, background_work=False))
    page = web.get("/setup?tab=import&source=spotify-library")
    assert "Skip choice · 1 track</label>" in page.text
    assert "1 tracks" not in page.text
    assert "Two choice · 2 tracks</label>" in page.text
