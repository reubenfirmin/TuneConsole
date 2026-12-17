"""Setup acknowledgment, automatic recovery and saved results."""
from contextlib import ExitStack, contextmanager
import io
import json
import socket
from threading import Event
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


def complete_spotify_job(spotify_app, page, *, status):
    with spotify_app.phase(status + '_backend_completion'):
        job = _wait_for_library_job(spotify_app, timeout=15, deferred=status == 'queued')
        assert job['status'] == status, job
    with spotify_app.phase(status + '_browser_poll'):
        page.clock.fast_forward(2500)
        expect(page.locator('#spotify-library-import-block')).to_have_text(
            'Your Spotify import is underway. We’ll notify you when it’s complete.')
        if status == 'done':
            page.get_by_role('link', name='View latest Spotify import report').click()
        else:
            expect(page.locator('#setup-import-summary [data-spotify-active]')).to_have_text('Queued')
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
    complete_spotify_job(spotify_app, page, status="done")
    expect(page.get_by_role("heading", name="Spotify import results")).to_be_visible()
    expect(page.get_by_role("rowheader", name="Selected mix", exact=True)).to_be_visible()
    expect(page.get_by_text("Excluded mix", exact=True)).to_have_count(0)
    expect(page.get_by_role('columnheader', name='Tracks added')).to_be_visible()
    expect(page.get_by_text('Imported into', exact=False)).to_have_count(0)
    expect(page.get_by_role("link", name="Open playlist organizer")).to_have_count(0)
    assert not spotify_app.first.created and not spotify_app.second.created
    ctx = spotify_app.app.state.ctx
    ctx.work.run_worker('playlist_mirror', ctx.background_jobs._mirror)
    assert not spotify_app.first.created
    assert spotify_app.second.added == [(spotify_app.second.created[0][0], ["chosen-song"])]
    playlist = spotify_app.store.playlists.get_playlists()[0]
    assert playlist.account_id == spotify_app.destination
    assert [row["videoId"] for row in spotify_app.second.get_playlist(
        playlist.provider_playlist_id, limit=None)["tracks"]] == ["chosen-song"]
    page.clock.fast_forward(1000)
    page.wait_for_function("""() => document.getAnimations().filter(a =>
        a.effect?.getTiming().iterations !== Infinity).every(a => a.playState !== 'running')""")
    expect(page.get_by_role('cell', name='Missing recording')).to_be_visible()
    expect(page.locator('.import-results details')).to_have_count(0)
    expect(page.get_by_role("link", name="Download unimported tracks and albums")).to_have_count(0)
    page.set_viewport_size({"width": 1920, "height": 1080})
    spotify_app.restart()
    page.goto(spotify_app.base + "/import/spotify-library/report")
    expect(page.get_by_role("heading", name="Spotify import results")).to_be_visible()
    expect(page.get_by_role("rowheader", name="Selected mix", exact=True)).to_be_visible()


def test_saved_album_with_multiple_artists_finishes_without_provider_lookup(spotify_app, page, monkeypatch):
    from tests.test_spotify_library_import import _zip

    title = 'In Search Of Sunrise 15'
    for browse in ('MPRE-short', 'MPRE-long'):
        spotify_app.store.collection.add_saved_album({
            'browse': browse, 'title': title, 'artist': 'Markus Schulz, Jerome Isma-Ae, Orkidea',
        }, account_id=spotify_app.destination)
    lookups = []

    def offline(*args, **kwargs):
        lookups.append(args)
        raise OSError('Album lookup unavailable')

    monkeypatch.setattr(spotify_app.second, 'search', offline)
    monkeypatch.setattr(spotify_app.second, 'get_album', offline)
    payload = _zip({'YourLibrary.json': {'albums': [
        {'album': title, 'artist': 'Markus Schulz', 'uri': 'spotify:album:sunrise'}]}})
    page.clock.install()
    page.goto(spotify_app.base + '/setup?tab=import')
    page.get_by_label('Import from').select_option('spotify-library')
    page.locator('input[type="file"][accept=".zip,application/zip"]').set_input_files({
        'name': 'spotify.zip', 'mimeType': 'application/zip', 'buffer': payload})
    page.get_by_role('button', name='Choose playlists and destination').click()
    page.get_by_label('YouTube Music destination').select_option(str(spotify_app.destination))
    page.get_by_role('button', name='Import selected music').click()
    complete_spotify_job(spotify_app, page, status='done')
    expect(page.get_by_text('0 unmatched · 1 skipped')).to_be_visible()
    expect(page.get_by_role('row', name=title, exact=False)).to_contain_text('Already in Collection')
    assert lookups == []


def test_spotify_restart_recognizes_saved_album_in_unmatched_results(spotify_app, page, monkeypatch):
    title = 'In Search Of Sunrise 15'
    spotify_app.store.collection.add_saved_album({
        'browse': 'MPRE-long', 'title': title, 'artist': 'Markus Schulz, Jerome Isma-Ae, Orkidea',
    }, account_id=spotify_app.destination)
    albums = [{'title': name, 'artist': 'Markus Schulz', 'uri': f'spotify:album:{index}'}
              for index, name in enumerate((title, 'In Search Of Sunrise 16'))]
    spotify_app.store.settings.save_spotify_import_job({
        'status': 'queued', 'account_id': spotify_app.destination, 'identity_label': 'Destination account',
        'source': {'playlists': [], 'albums': albums},
        'report': {'details': {'albums': [
            {'title': album['title'], 'artist': album['artist'], 'source_uri': album['uri'],
             'position': index, 'status': 'unmatched', 'reason': 'ambiguous'}
            for index, album in enumerate(albums)]}}})
    searches = []
    monkeypatch.setattr(spotify_app.second, 'search', lambda query, **kwargs: searches.append(query))
    spotify_app.restart()
    page.goto(spotify_app.base + '/setup?tab=import')
    page.get_by_role('link', name='View latest Spotify import report').click()
    expect(page.get_by_text('1 unmatched · 1 skipped')).to_be_visible()
    expect(page.get_by_role('row', name=title)).to_contain_text('Already in Collection')
    expect(page.get_by_role('row', name='In Search Of Sunrise 16')).to_contain_text('Several different albums match')
    assert searches == []


def test_spotify_restart_recovers_changed_youtube_entry_without_repeating_adds(spotify_app, page, monkeypatch):
    from tests.test_spotify_playlist_order import transfer_prepared_playlist
    from yt_playlist.controllers.spotify_library_parse import playlist_fingerprint
    from yt_playlist.library.spotify_library import commands

    store, account, client = spotify_app.store, spotify_app.destination, spotify_app.second
    tracks = [{'title': title, 'artist': 'Artist', 'album': '', 'uri': ''} for title in ('Song', 'Added')]
    selected = {'name': 'Recovered playlist', 'tracks': tracks}
    fingerprint = playlist_fingerprint(selected)
    original = client._catalog['chosen-song']
    original['setVideoId'] = 'original-row'
    partial = {**selected, 'resolution': [
        {'status': 'matched', 'match': original}, {'status': 'unmatched', 'match': None}]}
    transfer_prepared_playlist(commands(store), client, account, partial, fingerprint, 100)
    local = store.settings.spotify_transfer_receipts(account)[fingerprint]['local_playlist_id']
    remote = client.created[0][0]
    added = _track('added-video', 'Added', 'Artist', set_video_id='second-row')
    client._catalog['added-video'] = added
    client._search_results.append(added)
    read = client.get_playlist
    changed = False

    def changed_row(*args, **kwargs):
        nonlocal changed
        detail = read(*args, **kwargs)
        if not changed and len(store.playlists.device_playlist(local)['entries']) == 2:
            changed = True
            detail['tracks'][0] = {**detail['tracks'][0], 'setVideoId': 'temporary-row'}
        return detail

    monkeypatch.setattr(client, 'get_playlist', changed_row)
    from tests.test_playlist_mirroring import settle_mirror
    store.settings.save_spotify_import_job({
        'status': 'running', 'account_id': account, 'identity_label': 'Destination account',
        'source': {'playlists': [selected], 'albums': []}})
    page.set_viewport_size({'width': 1440, 'height': 1000})
    for restart in range(2):
        spotify_app.restart()
        page.goto(spotify_app.base + '/setup?tab=import')
        page.get_by_role('link', name='View latest Spotify import report').click()
        expect(page.get_by_role('rowheader', name=selected['name'])).to_be_visible()
        if restart == 0:
            assert not changed and client.added == [(remote, ['chosen-song'])]
            assert store.settings.spotify_import_job()['status'] == 'done'
            assert settle_mirror(store.youtube, local, {account: client}) == 'confirmed'
        assert changed and len(client.created) == 1
        assert client.added == [(remote, ['chosen-song']), (remote, ['added-video'])]
        assert [row['videoId'] for row in client._tracks[remote]] == ['chosen-song', 'added-video']
        assert store.youtube.mirror_state(local)['mirror_baseline']['items'][0]['handle'] == 'original-row'


def test_shutdown_after_first_add_counts_the_whole_local_batch(spotify_app, page, monkeypatch):
    from tests.test_spotify_library_import import SongClient, _playlists_zip
    from tests.web.test_spotify_data_route import BACKGROUND

    client = spotify_app.second = SongClient()
    spotify_app.restart()
    work = spotify_app.app.state.ctx.work
    store = spotify_app.store
    applied = Event()
    save = store.playlists.save_import_selection

    def interrupt_first_reply(*args, **kwargs):
        result = save(*args, **kwargs)
        if not applied.is_set():
            applied.set()
            deadline = time.monotonic() + 15
            while work.closing_reason != 'shutdown':
                assert time.monotonic() < deadline
                time.sleep(.02)
        return result

    monkeypatch.setattr(store.playlists, 'save_import_selection', interrupt_first_reply)
    titles = ['One', 'Two', 'Three']
    raw = _playlists_zip(*[(title, [title]) for title in titles])
    page.goto(spotify_app.base + '/setup?tab=import')
    page.get_by_label('Import from').select_option('spotify-library')
    page.locator('#spotify-library-import-block input[type=file]').set_input_files({
        'name': 'playlists.zip', 'mimeType': 'application/zip', 'buffer': raw})
    page.get_by_role('button', name='Choose playlists and destination').click()
    page.get_by_label('YouTube Music destination').select_option(str(spotify_app.destination))
    page.get_by_role('button', name='Import selected music').click()
    assert applied.wait(15)
    page.goto('about:blank')
    spotify_app.restart()
    assert not work.active
    spotify_app.app.state.ctx.work.coordinator.call(lambda: None, priority=BACKGROUND)
    job = _wait_for_library_job(spotify_app)
    assert job['status'] == 'done'
    assert job['report']['tracks_imported'] == 3
    assert [row['tracks_added'] for row in job['report']['details']['playlists']] == [1, 1, 1]
    spotify_app.restart()
    page.goto(spotify_app.base + '/import/spotify-library/report')
    expect(page.locator('.import-summary-stats dt:has-text("Tracks added") + dd')).to_have_text('3')
    expect(page.get_by_role('cell', name='1', exact=True)).to_have_count(3)
    assert not spotify_app.first.created and not client.created
    from tests.test_playlist_mirroring import settle_mirror
    saved = {p.title: p.id for p in store.playlists.get_playlists()}
    assert len(saved) == 3
    for title in titles:
        entry, = store.playlists.device_playlist(saved[title])['entries']
        assert entry['recording_id'] and entry['recording_id'] == store.tracks.recording_for_source('yt-' + title)
        assert settle_mirror(store.youtube, saved[title], {spotify_app.destination: client}) == 'confirmed'
    assert len(client.created) == 3
    assert [batch for _, batch in client.added] == [['yt-' + title] for title in titles]


def test_interrupted_import_resumes_retained_selection(spotify_app, page):
    spotify_app.store.settings.save_spotify_import_job({
        "status": "running", "account_id": spotify_app.destination, "identity_label": "Destination account",
        "source": {"playlists": [{"name": "Saved source", "tracks": [
            {"title": "Song", "artist": "Artist", "album": "", "uri": ""}]}], "albums": []}})
    page.set_viewport_size({"width": 1280, "height": 900})
    spotify_app.restart()
    page.goto(spotify_app.base + "/setup?tab=import")
    page.get_by_role('link', name='View latest Spotify import report').click()
    expect(page.get_by_role("rowheader", name="Saved source")).to_be_visible()
    assert not spotify_app.first.created and not spotify_app.second.created
    playlist, = spotify_app.store.playlists.get_playlists()
    assert playlist.track_count == 1 and playlist.account_id == spotify_app.destination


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
    first = complete_spotify_job(spotify_app, page, status='done')
    assert first['report']['tracks_imported'] == 101
    assert first['report']['tracks_unmatched'] == 0 and not spotify_app.second.created
    from tests.test_playlist_mirroring import settle_mirror
    saved, = spotify_app.store.playlists.get_playlists()
    clients = {spotify_app.destination: spotify_app.second}
    with pytest.raises(TimeoutError, match='second batch'):
        settle_mirror(spotify_app.store.youtube, saved.id, clients)
    expect(page.locator('.import-summary-stats dt:has-text("Tracks added") + dd')).to_have_text('101')
    page.screenshot(path=destination / 'spotify-partial-batch.png', full_page=True)
    expected = [f'vid_Song_{index}' for index in range(101)]
    remote = spotify_app.second.created[0][0]
    assert [entry['videoId'] for entry in spotify_app.second._tracks[remote]] == expected[:100]

    spotify_app.restart()
    page.goto(spotify_app.base + '/setup?tab=import')
    page.get_by_role('link', name='View latest Spotify import report').click()
    completed = _wait_for_library_job(spotify_app)
    report = completed['report']
    assert report['playlists_imported'] == 1 and report['tracks_imported'] == 101
    assert report['tracks_unmatched'] == 0
    assert report['details']['unmatched_tracks'] == []
    expect(page.get_by_role('rowheader', name='Road songs', exact=True)).to_be_visible()
    expect(page.get_by_text('1 playlist imported, 0 kept; 1 track added; 0 albums saved, 0 kept.')).to_have_count(0)
    expect(page.get_by_role('table')).to_have_count(1)
    assert len(spotify_app.second.created) == 1
    assert settle_mirror(spotify_app.store.youtube, saved.id, clients) == 'confirmed'
    assert [entry['videoId'] for entry in spotify_app.second._tracks[remote]] == expected
    saved, = spotify_app.store.playlists.get_playlists()
    assert [entry['primary_video_id'] for entry in spotify_app.store.playlists.device_playlist(
        saved.id)['entries']] == expected
    page.clock.fast_forward(1000)
    page.screenshot(path=destination / 'spotify-resumed-batch.png', full_page=True)
    spotify_app.restart()
    page.goto(spotify_app.base + '/import/spotify-library/report')
    expect(page.get_by_role('cell', name='Playlist created', exact=True)).to_be_visible()
    assert spotify_app.store.settings.spotify_import_job()['report'] == report
    assert [entry['videoId'] for entry in spotify_app.second._tracks[remote]] == expected
    page.clock.fast_forward(1000)
    page.screenshot(path=destination / 'spotify-resumed-batch-restarted.png', full_page=True)
