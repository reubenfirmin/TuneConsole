"""Independent visible Spotify import and retry after an early transfer failure."""
import json
from pathlib import Path

from playwright.sync_api import expect

from tests.browser.test_spotify_import_browser import spotify_app, complete_spotify_job  # noqa: F401
from tests.test_spotify_library_import import SongClient, _playlists_zip


def test_tools_setup_import_keeps_later_playlist_and_retries_saved_early_occurrences(
        spotify_app, page, monkeypatch):
    failing = [True]

    class Provider(SongClient):
        def create_playlist(self, title, description, **kwargs):
            remote = super().create_playlist(title, description, **kwargs)
            if failing[0] and title == 'Early songs':
                raise OSError('Controlled lost creation reply')
            return remote

    monkeypatch.setattr('yt_playlist.providers.spotify.track_metadata', lambda _uri: None)
    monkeypatch.setattr('yt_playlist.controllers.spotify_library.with_retry', lambda fn, **_kwargs: fn())
    spotify_app.second = Provider()
    spotify_app.restart()
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1080})
    page.clock.install()

    def settled():
        page.clock.fast_forward(1000)
        page.wait_for_function("""() => document.getAnimations().filter(a =>
            a.effect?.getTiming().iterations !== Infinity).every(a => a.playState !== 'running')""")

    page.goto(spotify_app.base + '/')
    page.get_by_role('button', name='Tools', exact=True).click()
    setup = page.get_by_role('link', name='Setup', exact=True)
    expect(setup).to_be_visible()
    page.clock.run_for(400)
    page.screenshot(path='/tmp/tuneconsole-root-review-2164-tools.png', full_page=True)
    setup.click()
    expect(page.get_by_role('heading', name='Setup', exact=True)).to_be_visible()
    page.get_by_role('tab', name='Import', exact=True).click()
    page.get_by_label('Import from').select_option('spotify-library')
    raw = _playlists_zip(('Early songs', ['One', 'Two', 'One']), ('Later songs', ['Three']))

    def upload():
        page.locator('input[type="file"][accept=".zip,application/zip"]').set_input_files({
            'name': 'review-library.zip', 'mimeType': 'application/zip', 'buffer': raw})
        page.get_by_role('button', name='Choose playlists and destination').click()
        expect(page.get_by_role('heading', name='Choose what to import')).to_be_visible()
        page.get_by_label('YouTube Music destination').select_option(str(spotify_app.destination))

    page.screenshot(path='/tmp/tuneconsole-root-review-2164-upload.png', full_page=True)
    upload()
    page.screenshot(path='/tmp/tuneconsole-root-review-2164-selection.png', full_page=True)
    page.get_by_role('button', name='Import selected music').click()
    first = complete_spotify_job(spotify_app, page, status='done',
                                poll_path='/import/spotify-library/status', poll_ms=5000)
    expect(page.get_by_role('heading', name='Spotify import results')).to_be_visible()
    expect(page.get_by_role('cell', name='Early songs', exact=True)).to_be_visible()
    assert first['report']['playlists_failed'] == first['report']['playlists_imported'] == 1
    saved = {p.title: spotify_app.store.playlists.device_playlist(p.id)
             for p in spotify_app.store.playlists.get_playlists()}
    assert list(r['primary_video_id'] for r in saved['Early songs']['entries']) == ['yt-One', 'yt-Two', 'yt-One']
    assert list(r['primary_video_id'] for r in saved['Later songs']['entries']) == ['yt-Three']
    settled()
    for width in (1440, 1920):
        page.set_viewport_size({'width': width, 'height': 1080})
        page.screenshot(path=f'/tmp/tuneconsole-root-review-2164-partial-{width}.png', full_page=True)
    failing[0] = False
    page.goto(spotify_app.base + '/setup?tab=import&source=spotify-library')
    upload()
    page.get_by_role('button', name='Import selected music').click()
    retried = complete_spotify_job(spotify_app, page, status='done',
                                  poll_path='/import/spotify-library/status', poll_ms=5000)
    expect(page.get_by_role('heading', name='Spotify import results')).to_be_visible()
    assert retried['report']['playlists_failed'] == 0
    assert len(spotify_app.second.created) == 2
    assert {p.title: spotify_app.store.playlists.device_playlist(p.id)
            for p in spotify_app.store.playlists.get_playlists()} == saved
    remote = [[r['videoId'] for r in spotify_app.second._tracks[p[0]]]
              for p in spotify_app.second.created]
    assert remote == [['yt-One', 'yt-Two', 'yt-One'], ['yt-Three']]
    settled()
    page.screenshot(path='/tmp/tuneconsole-root-review-2164-retried.png', full_page=True)
    assert not errors, errors
    Path('/tmp/tuneconsole-root-review-2164-browser.json').write_text(json.dumps({
        'entry': 'Home, Tools, Setup, Import, Spotify ZIP, selection, Import selected music',
        'first_report': first['report'], 'retry_report': retried['report'],
        'remote_sequences': remote, 'page_errors': errors,
        'controlled': 'Private file-backed full app; controlled provider with lost creation reply; no owner account writes',
    }, indent=2, default=str) + '\n')
