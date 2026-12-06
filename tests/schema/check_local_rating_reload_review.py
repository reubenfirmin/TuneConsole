"""Observe Local heart publication across a normal reload on a private library."""
import json
import socket
from time import perf_counter

import pytest
from playwright.sync_api import expect
import uvicorn

from tests.library_image.fixtures import report_file
from tests.live_server import LiveServer
from tests.schema.check_local_page_query_actual import local_page_app  # noqa: F401


@pytest.mark.browser
def test_local_navigation_paint_observation(local_page_app, page):
    app, store, evidence = local_page_app
    evidence['navigation'] = []
    page.add_init_script('''
        window.localReviewPaints = [];
        navigation.addEventListener('navigate', event => {
            window.localReviewStart = {url: event.destination.url, at: performance.now()};
        });
        navigation.addEventListener('navigatesuccess', () => {
            const start = window.localReviewStart;
            if (start) requestAnimationFrame(() => requestAnimationFrame(() => {
                window.localReviewPaints.push({...start, seconds: (performance.now() - start.at) / 1000});
            }));
        });
    ''')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
        with LiveServer(server, sockets=[sock]):
            base = f'http://127.0.0.1:{sock.getsockname()[1]}'
            try:
                for width, height in ((1440, 900), (1920, 1080)):
                    page.set_viewport_size({'width': width, 'height': height})
                    assert page.goto(base + '/privacy').ok
                    page.locator('#local-library-link').click()
                    page.wait_for_function('''window.localReviewPaints.some(
                        item => new URL(item.url).pathname === '/library/local')''')
                    expect(page.locator('.local-track-table tbody tr')).to_have_count(100)
                    expect(page.locator('main')).to_have_css('opacity', '1')
                    evidence['navigation'].append({'width': width, 'rows': 100,
                        'paint': page.evaluate("window.localReviewPaints.find(item => new URL(item.url).pathname === '/library/local')"),
                        'asset': page.locator('meta[name="app-asset-version"]').get_attribute('content')})
                    page.screenshot(path=report_file(f'local-navigation-painted-{width}.png'))
            finally:
                report_file('local-navigation-painted.json').write_text(json.dumps(evidence, indent=2))


@pytest.mark.browser
def test_local_rating_reload_observation(local_page_app, page):
    app, store, evidence = local_page_app
    observations = evidence['rating_observations'] = []
    errors = evidence['page_errors'] = []
    page.on('pageerror', lambda error: errors.append(str(error)))

    def response_seen(response):
        if '/rating' in response.url or '/now-playing/rate' in response.url:
            row = {'url': response.url, 'method': response.request.method,
                   'status': response.status, 'time': perf_counter()}
            try:
                row['body'] = response.json()
            except Exception as error:
                row['body_unavailable'] = str(error)
            observations.append(row)

    page.on('response', response_seen)
    page.on('requestfailed', lambda request: observations.append({
        'failed_url': request.url, 'method': request.method, 'failure': request.failure}))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        server = uvicorn.Server(uvicorn.Config(app, port=sock.getsockname()[1], log_level='warning'))
        with LiveServer(server, sockets=[sock]):
            base = f'http://127.0.0.1:{sock.getsockname()[1]}'
            try:
                for width, height in ((1440, 900), (1920, 1080)):
                    page.set_viewport_size({'width': width, 'height': height})
                    assert page.goto(base + '/privacy').ok
                    page.locator('#local-library-link').click()
                    expect(page.locator('.local-track-table tbody tr')).to_have_count(100)
                    page.wait_for_function('!navigation.transition')
                    heart = page.locator('.local-track-table .like-btn').first
                    initial = heart.get_attribute('aria-pressed')
                    wanted = 'INDIFFERENT' if initial == 'true' else 'LIKE'
                    row = {'width': width, 'initial_pressed': initial, 'wanted': wanted}
                    evidence.setdefault('clicks', []).append(row)
                    started = perf_counter()
                    with page.expect_response(lambda response: response.request.method == 'POST'
                                              and response.url.endswith('/rating')) as reply:
                        heart.click()
                    response = reply.value
                    result = row['saved_response'] = response.json()
                    row['click_to_response_seconds'] = perf_counter() - started
                    assert response.ok and result['ok'] is True
                    assert result['status'] == wanted
                    with store.read_view() as reader:
                        row['saved_sql_status'] = reader.tracks.recording_rating_status(result['recording_id'])
                    assert row['saved_sql_status'] == wanted
                    expect(heart).to_have_attribute('aria-pressed', str(wanted == 'LIKE').lower())
                    assert page.reload().ok
                    expect(page.locator('.local-track-table tbody tr')).to_have_count(100)
                    expect(page.locator('.local-track-table .like-btn').first).to_have_attribute(
                        'aria-pressed', str(wanted == 'LIKE').lower())
                    page.evaluate('window.scrollTo(0, 0)')
                    page.screenshot(path=report_file(f'confirmed-local-heart-{width}.png'))
                assert not errors, errors
            finally:
                evidence['pending_browser_ratings'] = page.evaluate(
                    "localStorage.getItem('tuneconsole-rating-captures')")
                page.screenshot(path=report_file('local-heart-final.png'))
                report_file('local-rating-reload.json').write_text(json.dumps(evidence, indent=2))
