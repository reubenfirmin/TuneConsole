"""Taste topics, keyboard navigation, saved controls and deferred diagnostics."""
import re
from pathlib import Path

import numpy as np
import pytest
from playwright.sync_api import expect

from yt_playlist.rec import rec_params
from yt_playlist.util.matching import identity_key


def test_genre_preference_sliders_render_as_compact_list(live_app, store, page, request):
    account = store.accounts.get_accounts()[0].id
    for family in ('House', 'Ambient', 'Techno', 'Jazz', 'Rock', 'Pop', 'Trance', 'Metal'):
        title = family + ' example'
        track = store.tracks.upsert_track('genre-layout-' + family.lower(), title, 'Test artist', None, None)
        store.tracks.set_track_genre(track, family)
        store.history.record_history_plays(account, 1.0, [title.lower() + '|test artist'],
                                           source_timezone='UTC')
    store.rec_model.set_weight('genre:other:psychedelic', 0.0, lo=0.0, now=1.0)
    store.rec_model.set_weight('genre:other:lounge', 0.0, lo=0.0, now=1.0)

    page.goto(live_app + '/taste')
    page.get_by_role('tab', name='Settings', exact=True).click()
    page.get_by_role('tablist', name='Settings sections', exact=True).get_by_role(
        'tab', name='Genres', exact=True).click()
    controls = page.locator('.taste-genre-controls')
    expect(controls.get_by_role('slider').first).to_be_visible()
    assert controls.get_by_role('slider').count() >= 6
    expect(controls.get_by_role('combobox')).to_have_count(0)
    expect(controls).to_contain_text('Suggest Psychedelic')
    expect(controls).to_contain_text('Suggest Lounge')
    expect(controls).not_to_contain_text('other:')
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 900})
        # Reset vertical scroll after earlier tab clicks without altering .taste-tabs scrollLeft.
        page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        expect(page.get_by_role('tab', name='Settings', exact=True)).to_be_in_viewport()
        page.screenshot(path=str(Path(request.config.getoption('output')) /
                                 f'genre-sliders-{width}.png'), full_page=True)













def test_taste_controls_survive_topic_switches_and_reload(live_app, store, page, request):
    iid = store.accounts.get_accounts()[0].id
    track = store.tracks.upsert_track("genre-test", "Genre test", "Test artist", None, None)
    store.tracks.set_track_genre(track, "Techno")
    store.history.record_history_plays(iid, 1.0, ["genre test|test artist"], source_timezone="UTC")
    store.rec_model.set_weight("genre:techno", 2.4, now=1.0)
    store.rec_proposals.put_proposals('choice_daily', {'schema': 1, 'at': 1, 'storage': {'deferred': True}}, 1)
    page.goto(live_app + "/setup")
    page.get_by_role('button', name='Tools', exact=True).click()
    expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
    page.get_by_role('link', name='Taste model', exact=True).click()
    expect(page.get_by_role('heading', name='Taste Model', exact=True)).to_be_visible()
    page.get_by_role('tab', name='Experiment', exact=True).click()
    page.get_by_role('tab', name='Preview & compare', exact=True).click()
    expect(page.get_by_role('heading', name='Preview & compare')).to_be_visible()
    page.get_by_text('Sample current suggestions', exact=True).click()
    page.get_by_role('button', name='Refresh sample', exact=True).click()
    expect(page.locator('#foryou-sample .sample-note')).to_contain_text('Sample updated')
    page.get_by_role('tab', name='Settings', exact=True).click()
    page.get_by_role('tab', name='Main controls', exact=True).click()
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'settings-main.png'), full_page=True)
    slider = page.locator("#param-breadth_bias")
    expect(slider).to_be_visible()
    with page.expect_response(lambda r: r.url.endswith("/taste/param") and r.status == 200):
        slider.evaluate("el => { el.value = '0.5'; el.dispatchEvent(new Event('input')); el.dispatchEvent(new Event('change')); }")
    assert rec_params.get_param(store, "breadth_bias") == 0.5
    expect(page.locator("#out-param-breadth_bias")).to_have_text("0.50")
    expect(page.locator("#foryou-sample")).to_have_class(re.compile(r"\bstale\b"))
    expect(page.locator("#foryou-sample .sample-note")).to_contain_text("Settings changed")
    subtabs = page.get_by_role("tablist", name="Settings sections", exact=True)
    page.get_by_role("tab", name="Experiment", exact=True).click()
    page.get_by_role("button", name="Refresh sample", exact=True).click()
    expect(page.locator('#foryou-sample .sample-note')).to_contain_text('Sample updated')
    expect(page.locator("#foryou-sample")).not_to_have_class(re.compile(r"\bstale\b"))
    page.get_by_role("tab", name="Overview", exact=True).click()
    page.get_by_role("tab", name="Settings", exact=True).click()
    subtabs.get_by_role("tab", name="Main controls", exact=True).click()
    expect(slider).to_have_value("0.5")

    page.get_by_role("tab", name="Listening choices", exact=True).click()
    expect(page.get_by_role('heading', name='Listening choices', exact=True)).to_be_visible()
    lead = page.locator('.taste-generated-lead')
    expect(lead).to_have_text('Listening choices')
    expect(lead.get_by_role('link')).to_have_count(0)
    expect(page.get_by_role('heading', name='Offers, choices and listening', exact=True)).to_be_visible()
    for width, height in ((1440, 1000), (1920, 1080)):
        page.set_viewport_size({'width': width, 'height': height})
        page.screenshot(path=str(Path(request.config.getoption('output')) /
                                 f'listening-choices-{width}.png'))
    page.get_by_role('tab', name='Settings', exact=True).click()
    subtabs.get_by_role('tab', name='Mix sources', exact=True).click()
    expect(page.get_by_role('heading', name='Mix source weights', exact=True)).to_be_in_viewport()
    expect(page.get_by_role('tab', name='Settings', exact=True)).to_have_attribute('aria-selected', 'true')
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'settings-mix.png'), full_page=True)
    source = page.locator("#lane-deep_cut")
    expect(source).to_be_visible()
    with page.expect_response(lambda r: r.url.endswith("/taste/weight") and r.status == 200):
        source.evaluate("el => { el.value = '1.8'; el.dispatchEvent(new Event('input')); el.dispatchEvent(new Event('change')); }")
    expect(page.locator("#out-lane-deep_cut")).to_have_text("×1.80")
    expect(page.locator("#taste-mix-save-status")).to_contain_text("Change saved")
    page.reload()
    expect(source).to_have_value("1.8")
    page.get_by_role("tab", name="Settings", exact=True).click()
    subtabs.get_by_role("tab", name="Genres", exact=True).click()

    genre = page.get_by_role("slider", name="How often to suggest Techno", exact=True)
    genre_pref = genre.locator("xpath=ancestor::div[contains(@class, 'genre-preference')][1]")
    settling = re.compile(r"\bhtmx-(?:added|settling)\b")
    expect(genre).to_be_visible()
    expect(genre_pref).not_to_have_class(settling)
    expect(genre).to_have_value("1")
    with page.expect_response(lambda r: r.url.endswith("/taste/genre-preference") and r.status == 200):
        genre.evaluate("el => { el.value = '2'; el.dispatchEvent(new Event('change', {bubbles: true})); }")
    # /taste/genre-preference swaps .genre-preference via outerHTML with HTMX's
    # default 20ms settle delay; HTMX attaches hx-post listeners to the swapped
    # controls during settle (removing htmx-added / htmx-settling). Wait for both
    # the swapped DOM and HTMX settle before dispatching the next change or click.
    expect(genre).to_have_attribute("aria-valuetext", "More often")
    expect(genre_pref).not_to_have_class(settling)
    expect(genre).to_have_value("2")
    assert store.rec_model.get_weights(now=1.0)["genre:techno"] == 3.0
    with page.expect_response(lambda r: r.url.endswith("/taste/genre-preference") and r.status == 200):
        genre.evaluate("el => { el.value = '0'; el.dispatchEvent(new Event('change', {bubbles: true})); }")
    expect(genre).to_have_attribute("aria-valuetext", "Less often")
    expect(genre_pref).not_to_have_class(settling)
    expect(genre).to_have_value("0")
    assert store.rec_model.get_weights(now=1.0)["genre:techno"] == pytest.approx(1.92)
    page.get_by_role("button", name="Exclude Techno for this session", exact=True).click()
    expect(genre).to_be_disabled()
    expect(genre_pref).not_to_have_class(settling)
    assert store.rec_model.get_weights(now=1.0)["genre:techno"] == 0.0
    page.get_by_role("button", name="Allow Techno for this session", exact=True).click()
    expect(genre).to_be_enabled()
    expect(genre_pref).not_to_have_class(settling)
    expect(genre).to_have_value("1")
    assert "genre:techno" not in store.rec_model.get_session_weights(now=1.0)
    assert store.rec_model.get_weights(now=1.0)["genre:techno"] == 2.4
    expect(page.locator("#taste-settings-panel")).not_to_contain_text("For You")
    page.reload()
    expect(genre).to_be_visible()
    subtabs.get_by_role("tab", name="Main controls", exact=True).click()
    expect(slider).to_be_visible()
    expect(slider).to_have_value("0.5")

    expect(subtabs.get_by_role("tab", name="Reset", exact=True)).to_have_count(0)
    expect(page.locator("#taste-settings-panel").get_by_role(
        "button", name="Reset all settings", exact=True)).to_have_count(0)
    subtabs.get_by_role("tab", name="Main controls", exact=True).click()
    expect(slider).to_have_value("0.5")

    # The primary bar supports the keyboard independently of settings subtabs.
    page.set_viewport_size({"width": 1280, "height": 900})
    topics = page.get_by_role("tablist", name="Taste Model sections", exact=True)
    topics.get_by_role("tab", name="Settings", exact=True).focus()
    page.keyboard.press("End")
    experiment_tab = topics.get_by_role("tab", name="Experiment", exact=True)
    expect(experiment_tab).to_be_focused()
    expect(experiment_tab).to_have_attribute("aria-selected", "true")
    page.reload()
    expect(experiment_tab).to_be_in_viewport()
    expect(page.locator("#taste-experiment-panel")).to_be_visible()
    page.evaluate("location.hash = 'profile'")
    expect(page.locator("#taste-profile-panel")).to_be_visible()
