"""The Album Share control keeps the album and player present after an export failure."""
import pytest
from playwright.sync_api import expect

from tests.browser.test_artist_album_browser import live_artist_app  # noqa: F401 - shared fixture

pytestmark = pytest.mark.browser


def test_share_failure_stays_on_album_and_a_later_complete_export_downloads(live_artist_app, page):
    page.goto(live_artist_app['base'] + '/album?browse=MPREb_x')
    expect(page.get_by_role('heading', name='The Album')).to_be_visible()
    page.evaluate("window.albumPlayer = document.querySelector('.global-now-playing')")
    share = page.get_by_role('button', name='Share album')
    expect(share).to_be_visible()
    page.route('**/album/MPREb_x/share.txt', lambda route: route.fulfill(status=503, body=''))
    share.click()
    status = page.locator('.album-share-status')
    expect(status).to_have_text('Couldn’t prepare a complete album share. Try again later.')
    expect(status).to_be_visible()
    assert page.url.endswith('/album?browse=MPREb_x')
    assert page.evaluate("albumPlayer === document.querySelector('.global-now-playing')")
    expect(page.locator('#navigation-error, .toast-err, [role=alertdialog]:visible')).to_have_count(0)
    page.screenshot(path='/tmp/tuneconsole-album-share-failure.png')
    page.unroute('**/album/MPREb_x/share.txt')
    with page.expect_download() as download:
        share.click()
    assert download.value.suggested_filename.endswith('.txt')
    expect(status).to_have_text('Album share downloaded.')
    expect(status).to_be_visible()
    assert page.url.endswith('/album?browse=MPREb_x')
    page.screenshot(path='/tmp/tuneconsole-album-share-success.png')
