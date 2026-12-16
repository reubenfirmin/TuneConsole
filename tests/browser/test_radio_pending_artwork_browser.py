"""Approved On Air pending artwork follows each stream's explicit work state."""
import pytest
from playwright.sync_api import expect

from tests.browser.radio_ui_support import radio_ui  # noqa: F401
from tests.template_support import web_templates


def test_pending_cards_keep_the_chosen_starting_slot(page, radio_ui):
    api = radio_ui
    api.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
        session=api.ready, tracks=api.tracks)
    api.state = {**api.ready, 'active_slot': 2, 'directions': []}
    page.reload()
    active = page.locator('.radio-direction.is-active')
    expect(active).to_have_attribute('data-slot', '2')
    api.state = {**api.ready, 'directions': [
        {**branch, 'active': branch['slot'] == 2} for branch in api.ready['directions']]}
    expect(active.locator('.radio-direction-heading')).to_be_enabled()
    expect(active).to_have_attribute('data-slot', '2')
    expect(active.locator('.radio-queue-status')).to_have_text('Up next')


@pytest.mark.parametrize('width,height', [(1440, 1000)])
def test_pending_stream_artwork_and_independent_refill(page, radio_ui, width, height):
    api = radio_ui
    page.set_viewport_size({'width': width, 'height': height})
    api.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
        session=api.ready, tracks=api.tracks)

    api.state = {**api.ready, 'directions': [
        {**branch, 'preparing': True, 'more_pending': False, 'tracks': []}
        for branch in api.ready['directions']]}
    page.reload()
    cards = page.locator('.radio-direction')
    tuning = page.locator('.radio-direction-tuning:visible')
    expect(tuning).to_have_count(4)
    expect(tuning.locator('path')).to_have_count(24)
    expect(page.locator('.radio-wave-landscape path')).to_have_count(14)
    expect(page.get_by_text('Tuning', exact=True)).to_have_count(0)
    expect(page.locator('.radio-proposed-placeholder')).to_have_count(0)
    # Inspect rendered movement, rather than only the declared animation name.
    path = tuning.first.locator('path').first
    before = path.evaluate('el => getComputedStyle(el).transform')
    page.wait_for_function('''before => getComputedStyle(document.querySelector(
        '.radio-direction-tuning path')).transform !== before''', arg=before)

    complete = [{**branch, 'preparing': False, 'more_pending': False,
                 'tracks': api.tracks[1 + index * 3:7 + index * 3]}
                for index, branch in enumerate(api.ready['directions'])]
    api.state = {**api.ready, 'directions': complete}
    expect(tuning).to_have_count(0)
    expect(page.locator('.radio-proposed-art:enabled')).to_have_count(24)
    expect(page.locator('.radio-proposed-placeholder')).to_have_count(0)

    # A complete, short stream is not evidence of running work.
    api.state = {**api.state, 'directions': [
        {**branch, 'tracks': branch['tracks'][:5]} if index == 0 else branch
        for index, branch in enumerate(complete)]}
    expect(cards.first.locator('.radio-proposed-track')).to_have_count(5)
    expect(page.locator('.radio-proposed-placeholder')).to_have_count(0)
    before_tracks = cards.last.locator('.radio-proposed-track').evaluate_all(
        'rows => rows.map(row => ({text: row.innerText, height: row.getBoundingClientRect().height}))')
    before_ink = cards.last.locator('.radio-proposed-info strong').first.evaluate(
        'el => getComputedStyle(el).color')

    # The active sixth-song refill and fourth-stream replacement coexist, but
    # reserve different surfaces and settle independently.
    pending = [{**branch, 'more_pending': index == 0, 'preparing': index == 3}
               for index, branch in enumerate(api.state['directions'])]
    api.state = {**api.state, 'directions': pending}
    placeholder = cards.first.locator('.radio-proposed-placeholder')
    expect(placeholder).to_have_count(1)
    expect(placeholder.locator('path')).to_have_count(6)
    invalidated = cards.last
    expect(invalidated).to_have_class('radio-direction is-filling is-invalidated')
    expect(invalidated.locator('.radio-proposed-track')).to_have_count(6)
    expect(invalidated.locator('.radio-proposed-art:enabled')).to_have_count(0)
    expect(invalidated.locator('.radio-direction-heading')).to_be_disabled()
    assert invalidated.locator('.radio-proposed-track').evaluate_all(
        'rows => rows.map(row => ({text: row.innerText, height: row.getBoundingClientRect().height}))') == before_tracks
    ink = invalidated.locator('.radio-proposed-info strong').first.evaluate(
        'el => getComputedStyle(el).color')
    assert ink != before_ink
    assert invalidated.locator('.radio-proposed-info strong').first.evaluate(
        'el => getComputedStyle(el).opacity') == '1'
    regular_height = cards.first.locator('.radio-proposed-track').first.bounding_box()['height']
    assert abs(placeholder.bounding_box()['height'] - regular_height) <= 1
    expect(tuning).to_have_count(0)

    api.state = {**api.state, 'directions': [
        {**branch, 'preparing': False, 'tracks': list(reversed(branch['tracks']))}
        if index == 3 else branch for index, branch in enumerate(pending)]}
    expect(page.locator('.radio-direction.is-invalidated')).to_have_count(0)
    expect(placeholder).to_have_count(1)
    expect(cards.last.locator('.radio-proposed-art:enabled')).to_have_count(6)
    api.state = {**api.state, 'directions': [
        {**branch, 'more_pending': False, 'tracks': complete[0]['tracks']}
        if index == 0 else branch for index, branch in enumerate(api.state['directions'])]}
    expect(placeholder).to_have_count(0)
    expect(cards.first.locator('.radio-proposed-art:enabled')).to_have_count(6)
    assert not api.starts and not api.stops and not api.errors
