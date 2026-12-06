"""Saved Vibe scores remain readable after removing the version disclosure."""
from pathlib import Path

from playwright.sync_api import expect

from tests.audio_model_support import save_measured_vibe
from tests.browser.test_song_actions_browser import song_app
from tests.musical_support import prepare_profiles


def test_track_vibe_scores_without_version_disclosure(song_app, page, request):
    store = song_app['store']
    prepare_profiles(store)
    recording = store.tracks.recording_for_source('owned-song')
    with store.conn:
        save_measured_vibe(store.conn, recording, 'relax', .7)
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(song_app['base'] + '/track/owned-song')
    evidence = page.locator('.track-musical-evidence')
    evidence.locator('> summary').click()
    vibes = evidence.locator('.track-vibe-evidence')
    vibes.locator('> summary').click()
    relax = vibes.locator('[data-vibe-evidence="relax"]')
    expect(relax).to_contain_text('70/100')
    expect(relax).to_contain_text('Audio model estimate')
    expect(evidence.get_by_text('Estimate versions', exact=True)).to_have_count(0)
    page.screenshot(path=Path(request.config.getoption('output')) / 'vibe-score-without-version.png', full_page=True)
