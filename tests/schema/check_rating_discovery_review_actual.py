"""Independent ordinary playlist discovery before the actual-library heart check."""
from urllib.parse import urlsplit
import json
import time

import pytest
from playwright.sync_api import expect

from tests.library_image.fixtures import report_file
from tests.schema.check_rating_capture_actual import test_actual_playlist_heart_during_worker_read as check_heart


@pytest.mark.browser
def test_find_playlist_then_rate_during_older_worker(page, monkeypatch):
    goto = page.goto
    entered = []
    navigation = {'requests': [], 'responses': [], 'failures': []}
    began = time.monotonic()
    page.on('request', lambda request: navigation['requests'].append({
        'url': request.url, 'method': request.method, 'at': time.monotonic() - began})
        if '/playlist/' in request.url else None)
    page.on('response', lambda response: navigation['responses'].append({
        'url': response.url, 'status': response.status, 'at': time.monotonic() - began})
        if '/playlist/' in response.url else None)
    page.on('requestfailed', lambda request: navigation['failures'].append({
        'url': request.url, 'failure': request.failure, 'at': time.monotonic() - began})
        if '/playlist/' in request.url else None)

    def ordinary_entry(url, *args, **kwargs):
        parsed = urlsplit(url)
        if parsed.path.startswith('/playlist/') and not entered:
            entered.append(parsed.path)
            goto(f'{parsed.scheme}://{parsed.netloc}/playlists', *args, **kwargs)
            page.screenshot(path=report_file('2161-review-playlists-entry.png'), full_page=True)
            link = page.locator(f'a.ptitle[href="{parsed.path}"]:visible').first
            if link.count() == 0:
                generated = page.get_by_role('button', name='Generated playlists', exact=False).filter(visible=True)
                expect(generated).to_be_visible()
                generated.click()
            expect(link).to_be_visible()
            link.scroll_into_view_if_needed()
            page.screenshot(path=report_file('2161-review-playlists-link.png'))
            navigation['clicked_link'] = link.evaluate('(el) => ({text: el.textContent, href: el.href, rect: el.getBoundingClientRect().toJSON()})')
            navigation['clicked_at'] = time.monotonic() - began
            link.click()
            try:
                # This bound diagnoses a delayed request; measured elapsed time
                # remains evidence and is not a new product speed requirement.
                expect(page.locator('tr.srow').first).to_be_visible(timeout=30000)
            finally:
                navigation.update(url=page.url, elapsed=time.monotonic() - began,
                    main_text=page.locator('main').inner_text()[:1500])
                page.screenshot(path=report_file('2161-review-playlist-navigation-result.png'))
                report_file('2161-review-playlist-navigation.json').write_text(json.dumps(navigation, indent=2))
            page.screenshot(path=report_file('2161-review-playlist-initial.png'), full_page=True)
            return None
        return goto(url, *args, **kwargs)

    monkeypatch.setattr(page, 'goto', ordinary_entry)
    # Keep the author's held worker, uncertain reply, shared-reader and SQL
    # outcome checks; renew the route through the visible ordinary playlist list.
    check_heart(page, monkeypatch, 1600)
    assert len(entered) == 1
