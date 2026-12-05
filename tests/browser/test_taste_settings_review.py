"""Independent navigation checks for the settings consolidation in #1867."""
from pathlib import Path

from playwright.sync_api import expect


def test_learning_category_adjustment_opens_its_moved_settings(live_app, page, request):
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/taste#learning')
    link = page.get_by_role('link', name='Adjust recommendation categories', exact=True)
    expect(link).to_be_visible()
    link.scroll_into_view_if_needed()
    output = Path(request.config.getoption('output'))
    page.screenshot(path=output / 'learning-category-settings-link.png')
    link.click()
    page.wait_for_function("location.hash !== '#learning'")
    if page.url.endswith('#generated'):
        expect(page.get_by_role('heading', name='Listening choices', exact=True)).to_be_visible()
    expect(page.get_by_role('tab', name='Settings', exact=True)).to_have_attribute(
        'aria-selected', 'true')
    expect(page.get_by_role('heading', name='Mix source weights', exact=True)).to_be_visible()
    page.screenshot(path=output / 'learning-category-settings-destination.png')
