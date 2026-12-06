"""Independent waiting-state review while a saved edit is still unresolved."""
import json
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.browser.test_merge_browser import live_merge_app  # noqa: F401

pytestmark = pytest.mark.browser


def test_interrupted_poll_keeps_merge_controls_waiting_until_the_saved_result(live_merge_app, page):
    case = live_merge_app
    page.set_viewport_size({'width': 1440, 'height': 1080})
    page.goto(case['base'] + '/playlists')
    table = page.locator('.playlist-table-card')
    for title in ('Mix A', 'Mix B'):
        table.get_by_role('row').filter(has_text=title).get_by_role('checkbox').check()
    page.get_by_role('button', name='Merge', exact=True).click()
    expect(page.get_by_role('heading', name='Merge 2 playlists')).to_be_visible()
    expect(page.get_by_text('2 / 2', exact=True)).to_be_visible()
    held, release = Event(), Event()
    posts, errors = [], []
    page.on('request', lambda request: posts.append(request.url)
            if request.method == 'POST' and urlsplit(request.url).path == '/merge/update' else None)
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.route('**/merge/update?job_id=*', lambda route: route.abort('failed'))

    def held_writer():
        held.set()
        assert release.wait(30)

    writer = case['ctx'].work.submit(held_writer)
    report = {'entry': 'Playlists, select Mix A/Mix B, Merge, uncheck Alpha Song',
              'controlled': 'Private app, writer held, status response interrupted'}
    try:
        assert held.wait(5)
        with page.expect_request(lambda request: request.method == 'GET'
                                 and urlsplit(request.url).path == '/merge'):
            page.locator('#merge-body input[type=checkbox]').first.uncheck()
        report['writer_still_held'] = not writer.done()
        report['draft_before_release'] = json.loads(case['store'].actions.get_draft(case['ids']).params_json)
        report['apply_enabled_before_release'] = page.get_by_role('button', name='Apply', exact=True).is_enabled()
        report['fields_busy_before_release'] = page.locator('.merge-fields').get_attribute('aria-busy')
        report['song_count_before_release'] = page.locator('.merge-sheet .count').inner_text()
        page.screenshot(path='/tmp/tuneconsole-root-review-2167-interrupted-poll-pending.png', full_page=True)
        assert report['writer_still_held']
        expect(page.get_by_role('button', name='Apply', exact=True)).to_be_disabled()
        expect(page.locator('#merge-body input[type=checkbox]').last).to_be_disabled()
        expect(page.locator('.merge-fields')).to_have_attribute('aria-busy', 'true')
    finally:
        release.set()
        writer.result(5)
        expect(page.get_by_text('1 / 2', exact=True)).to_be_visible()
        report['draft_after_release'] = json.loads(case['store'].actions.get_draft(case['ids']).params_json)
        report['posts'] = posts
        report['page_errors'] = errors
        Path('/tmp/tuneconsole-root-review-2167-interrupted-poll.json').write_text(json.dumps(report, indent=2) + '\n')
