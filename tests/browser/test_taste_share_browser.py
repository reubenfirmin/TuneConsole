"""Guest share layout and copy controls in the running desktop app."""
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.web.test_taste_share import profile
from yt_playlist.core.taste_share import decode_profile, encode_profile


pytestmark = pytest.mark.browser


def open_tools(page):
    toggle = page.get_by_role('button', name='Navigation menu', exact=True)
    if toggle.is_visible() and toggle.get_attribute('aria-expanded') != 'true':
        toggle.click()
    page.get_by_role('button', name='Tools', exact=True).click()
    expect(page.locator('.tools-pop')).to_have_css('opacity', '1')


@pytest.mark.parametrize('width', [1024, 1440])
def test_collection_download_saves_a_share_without_leaving_the_page(live_app, page, tmp_path, request, width):
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(live_app + '/setup')
    player = page.locator('.global-now-playing-slot').element_handle()
    open_tools(page)
    expect(page.locator('.tools-pop a[href="/share"]')).to_be_visible()
    page.get_by_role('button', name='Tools', exact=True).click()
    page.locator('.nav-group a[href="/playlists"]').click()
    expect(page.get_by_role('heading', name='Playlists', exact=True)).to_be_visible()
    open_tools(page)
    expect(page.locator('.tools-pop a[href="/share"]')).to_be_visible()
    expect(page.locator('.guest-nav-link')).to_be_hidden()
    assert player.evaluate('(node) => node.isConnected')
    page.screenshot(path=Path(request.config.getoption('output')) / f'share-tools-playlists-{width}.png')
    page.locator('.tools-pop a[href="/taste"]').click()
    expect(page.get_by_role('heading', name='Taste Model', exact=True)).to_be_visible()
    open_tools(page)
    share_link = page.locator('.tools-pop a[href="/share"]')
    expect(share_link).to_be_visible()
    expect(page.locator('.guest-nav-link')).to_be_hidden()
    assert player.evaluate('(node) => node.isConnected')
    page.screenshot(path=Path(request.config.getoption('output')) / f'share-tools-{width}.png')
    share_link.click()
    expect(page.get_by_role('heading', name='Share your collection')).to_be_visible()
    open_tools(page)
    expect(share_link).to_be_visible()
    expect(page.locator('.guest-nav-link')).to_be_hidden()
    expect(page.locator('.tools-pop a')).to_have_text([
        'Setup', 'Playlist organizer', 'Enrichment', 'Taste model', 'Share your collection',
        'Discovery pools', 'Audit', 'Custom commands', 'Local MCP'])
    page.get_by_role('button', name='Tools', exact=True).click()
    navigation = page.get_by_role('button', name='Navigation menu', exact=True)
    if navigation.is_visible() and navigation.get_attribute('aria-expanded') == 'true':
        navigation.click()
    with page.expect_download(timeout=5000) as pending:
        page.locator('a[href="/share/download"]').click()
    download = pending.value
    assert download.failure() is None
    assert download.suggested_filename == 'tuneconsole-taste.tctaste'
    path = tmp_path / download.suggested_filename
    download.save_as(path)
    document = decode_profile(path.read_bytes())
    assert document['playlists']
    assert page.url == live_app + '/share'
    assert player.evaluate('(node) => node.isConnected')
    expect(page.locator('a[href="/share/download"]')).to_be_visible()
    page.screenshot(path=Path(request.config.getoption('output')) / f'share-page-{width}.png')


def test_guest_share_page_and_copy_controls(live_app, page, request):
    page.route('https://art.test/cover.svg', lambda route: route.fulfill(
        status=200, content_type='image/svg+xml',
        body='<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><rect width="64" height="64" fill="#b54e73"/></svg>'))
    shared = profile()
    shared['catalog'][0]['thumbnail'] = 'https://art.test/cover.svg'
    page.goto(live_app + '/share')
    expect(page.get_by_role('heading', name='Share your collection')).to_be_visible()
    expect(page.get_by_role('button', name='Open as guest')).to_be_disabled()
    expect(page.get_by_label('Text file type')).to_be_hidden()
    with page.expect_file_chooser() as chooser:
        page.get_by_role('button', name='Choose file', exact=True).press('Enter')
    chooser.value.set_files({'name': 'friend.tctaste', 'mimeType': 'application/zip',
                             'buffer': encode_profile(shared)})
    expect(page.locator('.setup-selected-file')).to_have_text('friend.tctaste ×')
    expect(page.get_by_label('Text file type')).to_be_hidden()
    page.get_by_role('button', name='Clear selected file').click()
    expect(page.get_by_role('button', name='Choose file', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Open as guest')).to_be_disabled()
    expect(page.get_by_label('Text file type')).to_be_hidden()
    page.locator('input[name=file]').set_input_files({
        'name': 'friend.txt', 'mimeType': 'text/plain', 'buffer': b'Playlist\n'})
    expect(page.get_by_label('Text file type')).to_be_visible()
    page.get_by_label('Text file type').select_option('album')
    page.set_viewport_size({'width': 1024, 'height': 900})
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'share-text-selected.png'))
    page.get_by_role('button', name='Clear selected file').click()
    expect(page.get_by_label('Text file type')).to_be_hidden()
    page.locator('input[name=file]').set_input_files({
        'name': 'friend.tctaste', 'mimeType': 'application/zip', 'buffer': encode_profile(shared)})
    expect(page.get_by_label('Text file type')).to_be_hidden()
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'share-profile-selected.png'))
    page.get_by_role('button', name='Open as guest').click()
    expect(page.get_by_role('heading', name='Guest music')).to_be_visible()
    expect(page.locator('.guest-nav-link')).to_be_visible()
    expect(page.locator('.tools-menu')).to_be_hidden()
    expect(page.get_by_role('heading', name='Guest mixes')).to_be_visible()
    first_collection = page.locator('[data-collection-source="playlist:0"]')
    first_collection.locator('summary').click()
    expect(first_collection.locator('li')).to_have_count(2)
    cover = first_collection.locator('.taste-share-cover')
    expect(cover.locator('img')).to_have_js_property('naturalWidth', 64)
    expect(cover).to_have_css('border-radius', '12.5%')
    cover.hover()
    expect(cover.get_by_role('button', name='Play A set', exact=True)).to_have_css('opacity', '1')
    cover.locator('img').evaluate("image => image.dispatchEvent(new Event('error'))")
    expect(cover.locator('img')).to_have_count(0)
    expect(cover.locator('.entity-thumbnail-placeholder')).to_be_visible()
    assert first_collection.bounding_box()['width'] > 600
    expect(page.locator('.taste-share-import-compact')).not_to_have_attribute('open', '')
    page.locator('#taste-share-collection-search').fill('release')
    expect(page.locator('#taste-share-collection-count')).to_have_text('Showing 1 of 1 collections')
    expect(page.locator('.taste-share-collection-card:visible')).to_have_count(1)
    expect(page.locator('[data-collection-source="album:0"]')).to_be_visible()
    page.get_by_role('button', name='Playlists', exact=True).click()
    expect(page.locator('.taste-share-collection-card:visible')).to_have_count(0)
    page.locator('#taste-share-collection-search').fill('set')
    expect(first_collection).to_be_visible()
    expect(page.locator('.taste-share-collection-card:visible')).to_have_count(1)
    page.locator('[data-copy-source="playlist:0"]').click()
    expect(page.get_by_role('heading', name='Keep music in my playlists')).to_be_visible()
    expect(page.locator('#taste-share-copy-target')).to_have_value('new')
    expect(page.locator('#taste-share-copy-name')).to_have_value('A set')
    page.locator('[data-add-video="abcdefghijk"]').first.click()
    expect(page.locator('#taste-share-copy-source')).to_have_value('selection')
    page.get_by_role('button', name='Copy songs', exact=True).click()
    result = page.locator('#taste-share-copy-result')
    expect(result).to_contain_text('Playlist: Guest song')
    expect(result.get_by_role('heading', name='Added (1)')).to_be_visible()
    expect(result.get_by_role('listitem')).to_have_text('First · A')
    page.screenshot(path='/tmp/tuneconsole-taste-share-ui.png', full_page=True)
    page.get_by_role('button', name='Switch back to my music').click()
    expect(page.get_by_role('heading', name='Share your collection')).to_be_visible()
    assert re.search(r'Guest music', page.locator('.topbar').inner_text()) is None
    open_tools(page)
    expect(page.locator('.tools-pop a[href="/share"]')).to_be_visible()
    page.screenshot(path=Path(request.config.getoption('output')) / 'share-tools-after-guest.png')
