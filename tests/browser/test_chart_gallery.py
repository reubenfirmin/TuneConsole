"""Exercise the same component markup and stylesheet used on the feature pages."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.chart_gallery import render_gallery
from tests.visual_support import capture


@pytest.mark.browser
def test_live_chart_gallery(page, tmp_path, request):
    output = tmp_path / 'live.html'
    render_gallery(output)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(output.as_uri())
    page.evaluate('document.fonts.ready')
    covers = page.locator('.le-composition img')
    expect(covers).to_have_count(13)
    covers.evaluate_all('images => Promise.all(images.map(image => image.decode()))')
    expect(page.locator('.lp-history-row')).to_have_count(2)
    for width in (1024, 1440, 1920):
        page.set_viewport_size({'width': width, 'height': 960})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        for selector, fraction in [
            ('.taste-genre-bar:last-child .taste-share-track i', .2),
            ('.top-song-candle .tk-bar', .5),
            ('.dim-genre .tk-bar', .625),
            ('.tk-whisker', .75),
            ('.taste-liked-comparison-bar i', .72),
            ('.album-stars-fill', .86),
        ]:
            fill = page.locator(selector)
            if selector.startswith(('.top-song', '.taste-liked')):
                fill = fill.nth(1)
            actual = fill.evaluate('el => el.getBoundingClientRect().width / el.parentElement.getBoundingClientRect().width')
            assert actual == pytest.approx(fraction, abs=.001), selector
        capture(page, path=Path(request.config.getoption('output')) / f'gallery-{width}.png',
                full_page=True, animations='disabled')

    expect(page.locator('.tk-open')).to_have_count(1)
    assert page.locator('.taste-vibe-sampled').evaluate(
        "el => getComputedStyle(el).backgroundColor !== 'rgba(0, 0, 0, 0)'")
    expect(page.locator('.taste-layer-track b')).to_have_attribute('style', '--layer-neutral:50.0%')
    assert page.locator('.taste-preference-path-end').evaluate_all(
        "nodes => nodes.map(el => el.getAttribute('cy'))") == ['7', '29', '18']
    page.locator('.dim-genre').hover()
    tip = page.locator('.viz-tip.on')
    expect(tip).to_contain_text('10.0% to 25.0%')
    page.locator('.layer-ribbon .seg').first.focus()
    expect(tip).to_contain_text('Trip hop')
    page.keyboard.press('Tab')
    expect(tip).to_contain_text('Soul')

    expect(page.locator('.taste-choice-dial')).to_have_text('50%')
    expect(page.locator('.learning-dial-tick')).to_have_count(49)
    expect(page.locator('.learning-dial-value strong')).to_have_text('63%')
    assert page.locator('.learning-dial-fill').evaluate(
        'el => parseFloat(el.style.strokeDasharray)') == pytest.approx(.625 * 179.07, abs=.001)
    expect(page.locator('.rose-neutral')).to_have_count(3)
    expect(page.locator('.rose-svg').first.locator('.petal')).to_have_count(6)
    saved = page.locator('.rose-svg').nth(1)
    expect(saved.locator('.petal')).to_have_count(4)
    expect(saved.locator('.petal.away')).to_have_count(2)
    # Scrolling dismisses pointer tooltips. Bring the entire rose into view first.
    saved.evaluate("el => el.scrollIntoView({block:'center', behavior:'instant'})")
    saved.locator('.petal').first.hover()
    expect(tip).to_contain_text('Saved · House')

    buttons = page.locator('.playlist-influence-row')
    center = page.locator('.playlist-blend-center strong')
    buttons.first.click()
    buttons.nth(1).hover()
    expect(center).to_have_text('33%')
    page.locator('.gallery h1').hover()
    expect(center).to_have_text('52%')
    expect(buttons.first).to_have_attribute('aria-pressed', 'true')
    expect(page.locator('.playlist-blend-segment.is-muted')).to_have_count(2)
    buttons.last.focus()
    expect(center).to_have_text('15%')
    page.keyboard.press('Escape')
    expect(center).to_have_text('100%')
    expect(buttons.first).to_have_attribute('aria-pressed', 'false')

    shape = page.locator('.taste-eclecticism-shape')
    combined = shape.get_attribute('d')
    assert combined.endswith(' Z')
    page.get_by_role('button', name='Likes', exact=True).click()
    expect(page.locator('.taste-eclecticism-combined')).to_have_attribute('d', combined)
    expect(page.locator('.taste-eclecticism-point:visible')).to_have_count(5)
    assert shape.get_attribute('d').count('M') == 4 and 'Z' not in shape.get_attribute('d')
    page.locator('.taste-eclecticism-axis').nth(2).focus()
    expect(tip).to_contain_text('Unknown')
    expect(page.locator('.taste-shift-line').last).to_have_css('width', '0px')
    expect(page.locator('.sound-pair').last.locator('.sound-dot')).to_have_count(1)
    assert page.locator('.sound-dot').last.evaluate('el => el.style.left') == '50%'
    assert page.locator('.choice-band').first.evaluate(
        'el => [el.style.left, el.style.width, el.nextElementSibling.style.left]') == ['40%', '40%', '65%']

    expect(page.locator('.lp-total-bar')).to_have_count(5)
    expect(page.locator('.lp-feedback-liked')).to_have_count(5)
    expect(page.locator('.lp-discovery-line').first).to_have_attribute(
        'd', 'M0,30 L100,81M300,81 L300,13M500,64 L600,47')
    plot = page.locator('.lp-discovery-chart svg').first
    plot.focus()
    for _ in range(3):
        plot.press('ArrowLeft')
    readout = page.locator('.lp-discovery-readout')
    expect(readout).to_contain_text('4 new songs')
    plot.press('ArrowLeft')
    expect(readout).to_contain_text('— new songs')
    expect(page.locator('.lp-discovery-dot').first).to_be_hidden()
    plot.press('ArrowLeft')
    expect(readout).to_contain_text('0 new songs')
    expect(page.locator('.lp-discovery-dot').first).to_be_visible()
    line = page.locator('.lp-discovery-line').first
    original = line.evaluate('el => getComputedStyle(el).stroke')
    page.evaluate("document.documentElement.style.setProperty('--teal', 'rebeccapurple')")
    assert line.evaluate('el => getComputedStyle(el).stroke') != original
    # Keep the pointer away from other marks while keyboard focus scrolls the gallery.
    page.mouse.move(1, 1)
    page.locator('.lp-return-cell').first.focus()
    expect(tip).to_contain_text('9 songs of 10')
    expect(page.locator('.track-history-day')).to_have_count(4)
    page.locator('.track-history-day').last.focus()
    expect(tip).to_contain_text('4 listens')
    expect(page.locator('#enrich-run-2')).to_have_class('enrich-series enrich-repeat-series is-active')
    page.locator('#enrich-run-first-checks').focus()
    page.keyboard.press('Tab')
    expect(page.locator('#enrich-run-1')).to_be_focused()
    expect(page.locator('.enrich-series.is-active')).to_have_id('enrich-run-1')
    expect(page.locator('.le-composition > svg')).to_have_count(10)
    expect(page.locator('.le-orbit-rib')).to_have_count(45)
    expect(page.locator('.le-choice-shape')).to_have_count(44)
    expect(page.locator('.le-decisions [data-decision-day]')).to_have_count(1)
    expect(page.locator('.le-count-target')).to_have_count(14)
    expect(page.locator('.le-rating-heart')).to_have_count(3)
    expect(page.locator('.le-rating_share .le-orbit-number')).to_have_text('75%')
    expect(page.locator('.le-composition .pl-play')).to_have_count(0)
    layer = page.locator('.le-weave-layer').first
    layer.evaluate("el => el.scrollIntoView({block:'center', behavior:'instant'})")
    layer.focus()
    expect(tip).to_contain_text('Albums: 66 minutes')
    page.keyboard.press('Tab')
    expect(tip).to_contain_text('Mix Tapes: 75 minutes')
    page.locator('.le-count-day').nth(6).focus()
    expect(tip).to_contain_text('0 songs first recorded')
    expect(page.locator('.taste-vibe-distribution-point')).to_have_count(5)
    expect(page.locator('.taste-vibe-error-histogram')).to_have_count(2)
    assert page.locator('.taste-vibe-error-coverage').evaluate_all(
        'nodes => nodes.map(el => el.style.gridColumn)') == ['1', '3', '4']
    assert not errors
