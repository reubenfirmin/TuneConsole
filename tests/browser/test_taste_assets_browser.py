"""A retained document must load the chart code matching the incoming page."""
import re

from playwright.sync_api import expect

from tests.conftest import seed_catalog_track
from tests.browser.chart_canvas import check_canvas_recolor
from tests.derived_rating_support import seed_like
from tests.group_support import publish_keyed
from tests.liked_heatmap_support import canvas_pair_color


def test_taste_navigation_replaces_superseded_chart_factories(store, page, request):
    keys = [f'song {index}|artist' for index in range(8)]
    for index, key in enumerate(keys):
        seed_catalog_track(store, key, f'Song {index}', 'Artist', video_id=f'song-{index}')
    publish_keyed(store, [('Jazz', keys, .1)])
    seed_like(store, keys[0], 1)
    live_app = request.getfixturevalue('live_app')
    errors, script_requests = [], []
    page.on('pageerror', lambda error: errors.append(str(error)))

    def older_document(route):
        response = route.fetch()
        # A tab opened before an application update retains these older URLs.
        html = re.sub(r'((?:taste-liked-heatmap|taste-eclecticism|chart-matrix)\.js\?v=)[^"&]+',
                      r'\g<1>retained-version', response.text())
        route.fulfill(response=response, body=html)

    def chart_script(route):
        if not any(name in route.request.url for name in ('taste-liked-heatmap.js', 'taste-eclecticism.js', 'chart-matrix.js')):
            route.continue_()
            return
        script_requests.append(route.request.url)
        if 'retained-version' in route.request.url:
            if 'liked-heatmap' in route.request.url:
                # Controlled older factory: it can populate the selected label
                # but cannot paint the new canvas. This is not an installed
                # runtime capture or a claim about its historical implementation.
                script = '''function tasteLikedHeatmap() { return {
                  selectedId: 1, selectedName: 'Retained group', selectedLikes: 1,
                  comparisonId: 1, comparisonName: '', comparisonLikes: 1,
                  comparisonText: 'Same music group', comparisons: [],
                  zoomed: false, canZoomIn: false
                }; }'''
            elif 'chart-matrix' in route.request.url:
                script = 'function createLikenessMatrix() { throw Error("Superseded matrix renderer"); }'
            else:
                script = 'function tasteEclecticism() { throw Error("Superseded eclecticism factory"); }'
            route.fulfill(body=script, content_type='text/javascript')
        else:
            route.continue_()

    page.route('**/taste', older_document, times=1)
    page.route('**/static/taste-*.js?*', chart_script)
    page.route('**/static/chart-matrix.js?*', chart_script)
    page.goto(live_app + '/taste')
    expect(page.get_by_role('tab', name='Overview', exact=True)).to_be_visible()
    page.evaluate('''() => {
      window.retainedDocument = crypto.randomUUID();
      window.retainedHeatmap = tasteLikedHeatmap;
      window.retainedMatrix = createLikenessMatrix;
      window.retainedEclecticism = tasteEclecticism;
    }''')
    identity = page.evaluate('window.retainedDocument')
    page.get_by_role('link', name='Playlists', exact=True).first.click()
    expect(page.get_by_role('heading', name='Playlists', exact=True)).to_be_visible()
    page.get_by_role('button', name='Tools', exact=True).click()
    entry = page.get_by_role('link', name='Taste model', exact=True)
    expect(entry).to_be_visible()
    entry.click()
    expect(page.get_by_role('heading', name='Taste Model', exact=True)).to_be_visible()
    page.get_by_role('tab', name='Taste profile', exact=True).click()
    canvas = page.locator('.taste-liked-heatmap-canvas')
    expect(canvas).to_have_attribute('data-layout-ready', 'true')
    ids = canvas.evaluate('el => JSON.parse(el.dataset.groupIds)')
    assert canvas_pair_color(canvas, ids[0], ids[0])[3] == 255
    check_canvas_recolor(canvas, '--taste-heatmap-same')
    expect(page.locator('.taste-liked-heatmap-selected > strong')).to_have_text('Jazz')
    expect(page.locator('.taste-eclecticism')).to_be_visible()
    assert page.evaluate('window.retainedDocument') == identity
    assert page.evaluate('window.retainedHeatmap !== tasteLikedHeatmap')
    assert page.evaluate('window.retainedEclecticism !== tasteEclecticism')
    assert page.evaluate('window.retainedMatrix !== createLikenessMatrix')
    assert len(script_requests) == 6
    assert errors == []
