"""Inspect actual import results and omissions through ordinary Setup discovery."""
import csv
import io
import json
from pathlib import Path
import zipfile

import pytest
from playwright.sync_api import expect

from tests.browser.test_spotify_import_browser import complete_spotify_job, spotify_app


def _export(*, missing_track=True):
    song = {'track': {'trackName': 'Song', 'artistName': 'Artist', 'albumName': 'Alb'}}
    tracks = [song]
    if missing_track:
        tracks.append({'track': {'trackName': 'Missing recording', 'artistName': 'Missing artist',
                                'albumName': 'Missing track album', 'trackUri': 'spotify:track:missing'}})
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, 'w') as archive:
        archive.writestr('Playlist1.json', json.dumps({'playlists': [
            {'name': 'Selected mix', 'items': tracks},
            {'name': 'Excluded mix', 'items': [song]},
        ]}))
        archive.writestr('YourLibrary.json', json.dumps({'albums': [
            {'album': 'Missing saved album', 'artist': 'Missing album artist',
             'uri': 'spotify:album:missingalbum'}]}))
    return payload.getvalue()


@pytest.mark.browser
def test_saved_results_and_omissions_from_tools(spotify_app, page, output_path, monkeypatch):
    monkeypatch.setattr('yt_playlist.providers.spotify.track_metadata', lambda uri: None)
    destination = Path(output_path)
    destination.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1440, 'height': 1050})
    assert page.goto(spotify_app.base + '/playlists').ok
    page.get_by_role('button', name='Tools', exact=True).click()
    menu = page.locator('.tools-pop')
    expect(menu).to_have_css('opacity', '1')
    setup = menu.get_by_role('link', name='Setup', exact=True)
    expect(setup).to_be_visible()
    page.screenshot(path=destination / 'spotify-tools.png')
    setup.click()
    page.get_by_role('tab', name='Import', exact=True).click()
    page.clock.install()

    def choose_and_import(raw, label):
        page.get_by_label('Import from').select_option('spotify-library')
        page.locator('input[type="file"][accept=".zip,application/zip"]').set_input_files({
            'name': 'spotify-account-data.zip', 'mimeType': 'application/zip', 'buffer': raw})
        page.get_by_role('button', name='Choose playlists and destination').click()
        expect(page.get_by_role('heading', name='Choose what to import')).to_be_visible()
        page.get_by_label('YouTube Music destination').select_option(str(spotify_app.destination))
        page.get_by_label('Excluded mix', exact=False).uncheck()
        expect(page.get_by_label('Import 1 saved albums')).to_be_checked()
        page.screenshot(path=destination / f'spotify-selection-{label}.png', full_page=True)
        page.get_by_role('button', name='Import selected music').click()
        return complete_spotify_job(spotify_app, page, status='done',
            poll_path='/import/spotify-library/status', poll_ms=5000)

    job = choose_and_import(_export(), 'first')
    expect(page.get_by_role('heading', name='Spotify import results')).to_be_visible()
    expect(page.get_by_text('Imported into Destination account.', exact=True)).to_have_count(0)
    expect(page.get_by_role('cell', name='Selected mix', exact=True)).to_be_visible()
    expect(page.get_by_role('cell', name='Excluded mix', exact=True)).to_have_count(0)
    assert job['report']['tracks_imported'] == job['report']['playlists_imported'] == 1
    assert job['report']['tracks_unmatched'] == job['report']['albums_unmatched'] == 1
    assert spotify_app.first.created == []
    playlist, = spotify_app.store.playlists.get_playlists()
    assert playlist.account_id == spotify_app.destination
    assert [t['videoId'] for t in spotify_app.second.get_playlist(
        playlist.provider_playlist_id, limit=None)['tracks']] == ['chosen-song']

    def download_sheet(filename):
        with page.expect_download() as download:
            page.get_by_role('link', name='Download unimported tracks and albums').click()
        assert download.value.suggested_filename == 'spotify-unimported.csv'
        content = Path(download.value.path()).read_text(encoding='utf-8-sig')
        (destination / filename).write_text(content)
        return list(csv.DictReader(io.StringIO(content)))

    rows = download_sheet('spotify-unimported-first.csv')
    assert len(rows) == 2, rows
    assert {r['Title'] for r in rows} == {'Missing recording', 'Missing saved album'}, rows
    assert all(r['Reason'] for r in rows)
    missing, = [r for r in rows if r['Title'] == 'Missing recording']
    assert missing['Artist'] == 'Missing artist' and missing['Album'] == 'Missing track album'
    assert missing['Playlist'] == 'Selected mix'
    for width, height in ((1440, 1050), (1920, 1080)):
        page.set_viewport_size({'width': width, 'height': height})
        page.clock.fast_forward(1000)
        page.screenshot(path=destination / f'spotify-results-{width}.png', full_page=True)

    saved = job['report']
    spotify_app.restart()
    assert page.goto(spotify_app.base + '/import/spotify-library/report').ok
    expect(page.get_by_role('cell', name='Selected mix', exact=True)).to_be_visible()
    assert spotify_app.store.settings.spotify_import_job()['report'] == saved
    page.get_by_role('link', name='Open playlist organizer').click()
    expect(page).to_have_url(spotify_app.base + '/cleanup')
    expect(page.get_by_role('link', name='Selected mix', exact=True)).to_be_visible()
    page.clock.fast_forward(1000)
    page.wait_for_function("""() => document.getAnimations().filter(a =>
        a.effect?.getTiming().iterations !== Infinity).every(a => a.playState !== 'running')""")
    page.screenshot(path=destination / 'spotify-organizer.png', full_page=True)

    # A later source containing the already saved song keeps that playlist.
    # Its successful item must not enter the omissions download.
    page.goto(spotify_app.base + '/setup?tab=import')
    kept = choose_and_import(_export(missing_track=False), 'kept')
    expect(page.get_by_role('cell', name='Selected mix', exact=True)).to_have_count(0)
    assert kept['report']['playlists_skipped'] == 1
    assert kept['report']['playlists_imported'] == kept['report']['tracks_imported'] == 0
    rows = download_sheet('spotify-unimported-kept.csv')
    assert [r['Title'] for r in rows] == ['Missing saved album'], rows
    assert len(spotify_app.second.created) == 1
    (destination / 'spotify-results-evidence.json').write_text(json.dumps({
        'entry': 'Playlists > Tools > Setup > Import > Spotify playlists and albums',
        'asset': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'first_report': saved, 'kept_report': kept['report'],
        'transport': 'two controlled provider accounts; actual HTTP import and saved local results',
    }, indent=2))
