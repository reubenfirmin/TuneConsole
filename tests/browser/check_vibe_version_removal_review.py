"""Independent ordinary navigation to retained Vibe scores and their model map."""
import pytest
from playwright.sync_api import expect

from tests.audio_model_support import save_measured_vibe
from tests.browser.quiet_action_support import action_evidence
from tests.browser.test_song_actions_browser import song_app
from tests.musical_support import prepare_profiles
from yt_playlist.core import updatecheck

pytestmark = pytest.mark.browser


@pytest.fixture(autouse=True)
def development_build(monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '1.0.0.dev1')


def test_song_menu_reaches_retained_score_without_version_disclosure(song_app, page, action_evidence):
    store = song_app['store']
    prepare_profiles(store)
    recording = store.tracks.recording_for_source('owned-song')
    with store.conn:
        save_measured_vibe(store.conn, recording, 'relax', .7)
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    page.get_by_role('button', name='More actions for Owned Song', exact=True).click()
    entry = page.get_by_role('menuitem', name='Track details', exact=True)
    expect(entry).to_be_visible()
    page.screenshot(path='/tmp/tuneconsole-root-review-2179-track-menu.png')
    entry.click()
    evidence = page.locator('.track-musical-evidence')
    evidence.locator('> summary').click()
    vibes = evidence.locator('.track-vibe-evidence')
    vibes.locator('> summary').click()
    relax = vibes.locator('[data-vibe-evidence="relax"]')
    expect(relax).to_contain_text('70/100')
    expect(relax).to_contain_text('Audio model estimate')
    expect(evidence.get_by_text('Estimate versions', exact=True)).to_have_count(0)
    page.screenshot(path='/tmp/tuneconsole-root-review-2179-track-score.png', full_page=True)


def test_model_map_exposes_source_priority_and_ordinary_grooming(live_app, page):
    page.set_viewport_size({'width': 1440, 'height': 1100})
    page.goto(live_app + '/enrich')
    page.get_by_role('button', name='Tools', exact=True).click()
    menu = page.locator('.tools-pop')
    expect(menu).to_have_css('opacity', '1')
    menu.get_by_role('link', name='Audit', exact=True).click()
    page.locator('.audit-tabs').get_by_role('link', name='Model map', exact=True).click()
    expect(page.locator('#mm-canvas')).to_have_attribute('data-settled', 'true')
    page.screenshot(path='/tmp/tuneconsole-root-review-2179-model-map.png')
    for name, phrase, suffix in (
        ('Musical character profile', 'direct specialist measurement, artist evidence estimate, then fitted AcousticBrainz estimate', 'priority'),
        ('Vibe artist evidence rule', 'Scores have no version stamp.', 'grooming'),
    ):
        page.get_by_role('combobox', name='Find a model or feature').fill(name)
        page.locator('#mm-results').get_by_role('button', name=name, exact=False).click()
        panel = page.get_by_role('dialog', name=name, exact=True)
        expect(panel).to_contain_text(phrase)
        page.screenshot(path=f'/tmp/tuneconsole-root-review-2179-model-{suffix}.png')
        panel.get_by_role('button', name='Close model details', exact=True).click()
