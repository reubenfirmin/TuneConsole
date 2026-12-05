"""Inspect settled source artwork and retained playlist data after normal journeys."""
import hashlib
import json
from pathlib import Path

import pytest

from tests.browser.test_mixed_playback_browser import (
    mixed_app,  # noqa: F401
    test_confirmed_local_album_plays_from_library_and_survives_artist_navigation as _album,
    test_confirmed_sources_share_one_track_and_saved_playlist_uses_available_audio as _sources,
)


@pytest.mark.browser
@pytest.mark.parametrize('journey', ['sources', 'album'])
def test_recording_workflow_retains_rendered_and_saved_identity(
        mixed_app, page, monkeypatch, store, request, record_property, journey):
    report = Path('/tmp/tuneconsole-root-review-2022-settled-20261204')
    report.mkdir(exist_ok=True)
    original_screenshot = page.screenshot
    receipts = []

    def settled_screenshot(*args, **kwargs):
        page.evaluate('''async () => {
            await Promise.all(document.getAnimations().filter(animation =>
                Number.isFinite(animation.effect?.getTiming().iterations))
                .map(animation => animation.finished.catch(() => {})));
        }''')
        if Path(kwargs.get('path', '')).name == 'matched-local-artwork.png':
            # Row hover scrolls the wide table to its far side. Return its
            # horizontal viewport to the artwork before judging the capture.
            scroll = page.locator('.local-track-card').evaluate('''card => {
                const before = card.scrollLeft;
                card.scrollLeft = 0;
                return {before, after: card.scrollLeft, width: card.clientWidth,
                    contents: card.scrollWidth};
            }''')
            receipts.append({'table_scroll': scroll})
        scripts = page.locator('script[src]').evaluate_all(
            "scripts => scripts.map(script => script.src).filter(src => src.includes('playback-controller.js'))")
        for url in scripts:
            response = page.request.get(url)
            assert response.status == 200
            receipts.append({'script': url, 'sha256': hashlib.sha256(response.body()).hexdigest()})
        kwargs['path'] = str(report / Path(kwargs['path']).name)
        return original_screenshot(*args, **kwargs)

    monkeypatch.setattr(page, 'screenshot', settled_screenshot)
    if journey == 'sources':
        _sources(mixed_app, page, monkeypatch, store, request)
        playlist, = (row for row in store.playlists.get_playlists() if row.title == 'Exact sources')
        saved = store.playlists.device_playlist(playlist.id)
        assert len(saved['entries']) == 1
        recording = store.tracks.recording_for_source('video-a')
        assert saved['entries'][0]['recording_id'] == recording
        receipts.append({'playlist_id': playlist.id, 'saved': saved})
    else:
        _album(mixed_app, page, store, request, record_property)
        page.screenshot(path=report / 'artist-navigation-playing.png', full_page=True)
        receipts.append({'artist': page.locator('main.page-artist').inner_text(),
                         'dock': page.locator('.global-now-playing .hs-now-title').inner_text(),
                         'listens': store.history.listening_window_plays(0, 10**12)})
    (report / f'{journey}-observations.json').write_text(json.dumps(receipts, indent=2) + '\n')
