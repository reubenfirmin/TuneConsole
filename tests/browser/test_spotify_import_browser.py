"""Ordinary Setup import, saved results, organizer and failure download."""
from contextlib import ExitStack, contextmanager
import io
import json
import socket
import time
import zipfile
from types import SimpleNamespace

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import FakeClient, _track
from tests.home_fixture_support import returning_listener
from tests.live_server import LiveServer
from tests.web.test_spotify_data_route import _wait_for_library_job
from yt_playlist.web.app import create_app

pytestmark = pytest.mark.browser


@pytest.fixture
def spotify_app(store, record_property):
    @contextmanager
    def phase(name):
        began = time.perf_counter()
        try:
            yield
        finally:
            record_property('spotify_browser_' + name + '_seconds', time.perf_counter() - began)

    began = time.perf_counter()
    first = store.accounts.upsert_account("First account", None, True)
    second = store.accounts.upsert_account("Destination account", None, False)
    returning_listener(store, 'mixes', now=1000)
    first_song = _track("first-song", "Song", "Artist")
    chosen_song = _track("chosen-song", "Song", "Artist")
    first_client = FakeClient(search_results=[first_song], catalog={"first-song": first_song})
    second_client = FakeClient(search_results=[chosen_song], catalog={"chosen-song": chosen_song})
    clock = [1000]
    state = SimpleNamespace(store=store, first=first_client, second=second_client,
                            destination=second, phase=phase, clock=clock)
    with ExitStack() as resources:
        def restart():
            resources.close()
            app = create_app(store, lambda: {first: state.first, second: state.second},
                             now_fn=lambda: clock[0], background_work=False)
            sock = resources.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
            resources.enter_context(LiveServer(server, sockets=[sock]))
            state.base, state.app = f"http://127.0.0.1:{port}", app
        state.restart = restart
        restart()
        record_property('spotify_browser_app_construction_seconds', time.perf_counter() - began)
        yield state


def complete_spotify_job(spotify_app, page, *, status, poll_path, poll_ms):
    with spotify_app.phase(status + '_backend_completion'):
        job = _wait_for_library_job(spotify_app, timeout=15)
        assert job['status'] == status, job
    with spotify_app.phase(status + '_browser_poll'):
        if page.locator(f'[hx-get="{poll_path}"]').count():
            with page.expect_response(lambda response: response.request.method == 'GET'
                    and response.url.split('?')[0].endswith(poll_path)) as response:
                page.clock.fast_forward(poll_ms)
            assert response.value.status == 200
    return job



def test_zip_import_selected_destination_and_actual_results(spotify_app, page, monkeypatch):
    monkeypatch.setattr("yt_playlist.providers.spotify.track_metadata", lambda uri: None)
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("Playlist1.json", json.dumps({"playlists": [
            {"name": name, "items": [
                {"track": {"trackName": "Song", "artistName": "Artist"}},
                {"track": {"trackName": "Missing recording", "artistName": "Missing artist",
                           "albumName": "Missing album", "trackUri": "spotify:track:missing"}}]}
            for name in ("Selected mix", "Excluded mix")]}))
    page.set_viewport_size({"width": 1280, "height": 900})
    page.clock.install()
    page.goto(f"{spotify_app.base}/setup?tab=import")
    page.get_by_label("Import from").select_option("spotify-library")
    page.locator('input[type="file"][accept=".zip,application/zip"]').set_input_files({
        "name": "spotify-account-data.zip", "mimeType": "application/zip", "buffer": payload.getvalue()})
    page.get_by_role("button", name="Choose playlists and destination").click()
    expect(page.get_by_role("heading", name="Choose what to import")).to_be_visible()
    page.get_by_label("YouTube Music destination").select_option(str(spotify_app.destination))
    page.get_by_label("Excluded mix", exact=False).uncheck()
    assert spotify_app.first.created == spotify_app.second.created == []
    page.get_by_role("button", name="Import selected music").click()
    complete_spotify_job(spotify_app, page, status="done",
                         poll_path="/import/spotify-library/status", poll_ms=5000)
    expect(page.get_by_role("heading", name="Spotify import results")).to_be_visible()
    expect(page.get_by_role("cell", name="Selected mix", exact=True)).to_be_visible()
    expect(page.get_by_role("cell", name="Excluded mix", exact=True)).to_have_count(0)
    expect(page.get_by_role('columnheader', name='Tracks added')).to_have_count(0)
    expect(page.get_by_text('Imported into', exact=False)).to_have_count(0)
    expect(page.get_by_role("link", name="Open playlist organizer")).to_be_visible()
    assert spotify_app.first.created == []
    assert spotify_app.second.added == [(spotify_app.second.created[0][0], ["chosen-song"])]
    playlist = spotify_app.store.playlists.get_playlists()[0]
    assert playlist.account_id == spotify_app.destination
    assert [row["videoId"] for row in spotify_app.second.get_playlist(
        playlist.provider_playlist_id, limit=None)["tracks"]] == ["chosen-song"]
    page.clock.fast_forward(1000)
    page.wait_for_function("""() => document.getAnimations().filter(a =>
        a.effect?.getTiming().iterations !== Infinity).every(a => a.playState !== 'running')""")
    with page.expect_download() as download:
        page.get_by_role("link", name="Download unimported tracks and albums").click()
    assert download.value.suggested_filename == "spotify-unimported.csv"
    from pathlib import Path
    sheet = Path(download.value.path()).read_text(encoding="utf-8-sig")
    assert "Missing recording" in sheet and "Selected mix" in sheet and "Excluded mix" not in sheet
    page.set_viewport_size({"width": 1920, "height": 1080})
    spotify_app.restart()
    page.goto(spotify_app.base + "/import/spotify-library/report")
    expect(page.get_by_role("heading", name="Spotify import results")).to_be_visible()
    expect(page.get_by_role("cell", name="Selected mix", exact=True)).to_be_visible()
    page.get_by_role("link", name="Open playlist organizer").click()
    expect(page).to_have_url(spotify_app.base + "/cleanup")


def test_interrupted_import_exposes_retained_selection(spotify_app, page):
    spotify_app.store.settings.save_spotify_import_job({
        "status": "running", "account_id": spotify_app.destination, "identity_label": "Destination account",
        "source": {"playlists": [{"name": "Saved source", "tracks": [
            {"title": "Song", "artist": "Artist", "album": "", "uri": ""}]}], "albums": []}})
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(spotify_app.base + "/setup?tab=import&source=spotify-library")
    expect(page.get_by_role("heading", name="Choose what to import")).to_be_visible()
    expect(page.get_by_label("Saved source · 1 track", exact=True)).to_be_checked()
    expect(page.get_by_role("button", name="Import selected music")).to_be_visible()
    assert spotify_app.first.created == spotify_app.second.created == []


def test_partial_batch_retry_retains_actual_added_count_and_complete_order(
        spotify_app, page, monkeypatch, output_path):
    from pathlib import Path
    from tests.test_review_acceptance import SearchClient, spotify_zip

    class FailSecondBatch(SearchClient):
        calls = 0

        def add_playlist_items(self, playlistId, videoIds, *, duplicates=False):
            self.calls += 1
            if self.calls == 2:
                raise TimeoutError('second batch did not complete')
            return super().add_playlist_items(playlistId, videoIds, duplicates=duplicates)

    monkeypatch.setattr('yt_playlist.providers.spotify.track_metadata', lambda uri: None)
    spotify_app.second = FailSecondBatch()
    spotify_app.restart()
    destination = Path(output_path)
    destination.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1440, 'height': 1050})
    page.clock.install()
    page.goto(spotify_app.base + '/setup?tab=import')
    page.get_by_label('Import from').select_option('spotify-library')
    page.locator('input[type="file"][accept=".zip,application/zip"]').set_input_files({
        'name': 'spotify-account-data.zip', 'mimeType': 'application/zip', 'buffer': spotify_zip(101)})
    page.get_by_role('button', name='Choose playlists and destination').click()
    page.get_by_label('YouTube Music destination').select_option(str(spotify_app.destination))
    page.get_by_role('button', name='Import selected music').click()
    first = complete_spotify_job(spotify_app, page, status='done',
        poll_path='/import/spotify-library/status', poll_ms=5000)
    assert first['report']['tracks_imported'] == 100
    assert first['report']['tracks_unmatched'] == 1
    row = page.get_by_role('row').filter(has=page.get_by_role('cell', name='Road songs', exact=True))
    cells = row.get_by_role('cell')
    expect(cells.nth(0)).to_have_text('Playlist')
    expect(cells.nth(1)).to_have_text('Road songs')
    expect(cells.nth(2)).to_have_text('Playlist transfer unfinished')
    expect(cells.nth(3).locator('summary')).to_have_text('1 track')
    cells.nth(3).locator('summary').click()
    expect(cells.nth(3).locator('li')).to_contain_text('Song 100 — Artist')
    page.screenshot(path=destination / 'spotify-partial-batch.png', full_page=True)
    expected = [f'vid_Song_{index}' for index in range(101)]
    remote = spotify_app.second.created[0][0]
    assert [entry['videoId'] for entry in spotify_app.second._tracks[remote]] == expected[:100]

    # Retry through the ordinary upload, preserving the existing destination
    # and its confirmed prefix rather than creating another provider playlist.
    page.goto(spotify_app.base + '/setup?tab=import&source=spotify-library')
    page.locator('input[type="file"][accept=".zip,application/zip"]').set_input_files({
        'name': 'spotify-account-data.zip', 'mimeType': 'application/zip', 'buffer': spotify_zip(101)})
    page.get_by_role('button', name='Choose playlists and destination').click()
    expect(page.get_by_role('heading', name='Choose what to import')).to_be_visible()
    page.get_by_label('YouTube Music destination').select_option(str(spotify_app.destination))
    page.get_by_role('button', name='Import selected music').click()
    completed = complete_spotify_job(spotify_app, page, status='done',
        poll_path='/import/spotify-library/status', poll_ms=5000)
    report = completed['report']
    assert report['playlists_imported'] == report['tracks_imported'] == 1
    assert report['tracks_unmatched'] == 0
    assert report['details']['unmatched_tracks'] == []
    expect(page.get_by_role('cell', name='Road songs', exact=True)).to_have_count(0)
    expect(page.get_by_text('1 playlist imported, 0 kept; 1 track added; 0 albums saved, 0 kept.')).to_have_count(0)
    expect(page.get_by_role('table')).to_have_count(0)
    assert len(spotify_app.second.created) == 1
    assert [entry['videoId'] for entry in spotify_app.second._tracks[remote]] == expected
    saved, = spotify_app.store.playlists.get_playlists()
    assert [entry['primary_video_id'] for entry in spotify_app.store.playlists.device_playlist(
        saved.id)['entries']] == expected
    page.clock.fast_forward(1000)
    page.screenshot(path=destination / 'spotify-resumed-batch.png', full_page=True)
    spotify_app.restart()
    page.goto(spotify_app.base + '/import/spotify-library/report')
    expect(page.get_by_role('cell', name='Existing import completed', exact=True)).to_have_count(0)
    assert spotify_app.store.settings.spotify_import_job()['report'] == report
    assert [entry['videoId'] for entry in spotify_app.second._tracks[remote]] == expected
    page.clock.fast_forward(1000)
    page.screenshot(path=destination / 'spotify-resumed-batch-restarted.png', full_page=True)
