"""Single CSS delivery and isolation of each page's stylesheet sections."""
import json
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.style_support import styles


SHARED = ('tokens', 'app', 'components', 'tables', 'song-actions', 'genre-controls',
          'visualization-tooltips', 'playback', 'album-listening', 'onboarding-playback',
          'storage-maintenance')
TRAILING = ('setup-status', 'music-search', 'custom-commands')


def test_navigation_keeps_one_loaded_stylesheet(page, live_app):
    requested, errors = [], []
    page.on('request', lambda request: requested.append(urlsplit(request.url).path)
            if request.resource_type == 'stylesheet' else None)
    page.on('pageerror', lambda error: errors.append(error.stack))
    page.route('https://**', lambda route: route.abort())
    page.goto(live_app + '/playlists')
    page.evaluate('window.stylesheetDocument = crypto.randomUUID()')
    identity = page.evaluate('window.stylesheetDocument')
    for path in ('/taste', '/enrich', '/mcp', '/schema-admin', '/model-admin', '/setup', '/playlists'):
        page.evaluate('path => navigation.navigate(path).finished', path)
        expect(page.locator('#app-page')).to_be_visible()
        assert urlsplit(page.url).path == path
        assert page.evaluate('window.stylesheetDocument') == identity
        expect(page.locator('link[rel="stylesheet"]')).to_have_count(1)
        assert page.evaluate('document.styleSheets[0].disabled') is False
        expect(page.locator('body')).to_have_css('background-color', 'rgb(11, 9, 32)')
    assert requested == ['/static/app-styles.css']
    assert not errors, json.dumps(errors, indent=2)


def test_installed_stylesheet_delivery(page, request):
    origin = request.config.getoption('base_url')
    if not origin:
        pytest.skip('Use --base-url for read-only installed-app inspection')
    assert urlsplit(origin).hostname in ('localhost', '127.0.0.1', '::1')
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    report = {'responses': [], 'errors': []}
    page.on('pageerror', lambda error: report['errors'].append(str(error)))
    page.on('response', lambda response: report['responses'].append({
        'url': response.url, 'status': response.status, 'headers': response.headers}))

    def read_only(route):
        if route.request.method not in ('GET', 'HEAD'):
            route.fulfill(json={})
        elif urlsplit(route.request.url).hostname not in ('localhost', '127.0.0.1', '::1'):
            route.abort()
        else:
            route.continue_()

    # This is delivery inspection, not the cache regression: intercept writes
    # and the player socket so it cannot change the installed library/player.
    page.route('**/*', read_only)
    page.route_web_socket('**/player/ws*', lambda socket: None)
    page.set_viewport_size({'width': 1440, 'height': 1000})
    try:
        response = page.goto(origin.rstrip('/') + '/playlists', wait_until='domcontentloaded')
        assert response.ok
        href = page.locator('link[rel="stylesheet"]').get_attribute('href')
        css = page.request.get(origin.rstrip('/') + href)
        report.update(document_headers=response.headers, stylesheet_url=href,
                      stylesheet_headers=css.headers, stylesheet_sha256=sha256(css.body()).hexdigest(),
                      document_version=page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                      body_background=page.locator('body').evaluate('el => getComputedStyle(el).backgroundColor'))
        source = Path(__file__).resolve().parents[2] / 'src/yt_playlist/web/static/app-styles.css'
        report['source_sha256'] = sha256(source.read_bytes()).hexdigest()
        assert css.ok and 'immutable' in css.headers['cache-control']
        assert report['stylesheet_sha256'] == report['source_sha256']
        page.reload(wait_until='domcontentloaded')
        assert page.locator('link[rel="stylesheet"]').get_attribute('href') == href
        page.screenshot(path=output / 'installed-stylesheet.png', full_page=True)
        assert not report['errors']
    finally:
        (output / 'installed-stylesheet.json').write_text(json.dumps(report, indent=2))


SECTION_CASCADE_PAGES = (
    ('/playlists', ('library-controls', 'generated-mixes', 'mix-feedback', 'home-discovery',
                    'library', 'library-tables', 'artwork')),
    ('/taste', ('library-controls', 'generated-mixes', 'mix-feedback', 'visualizations',
               'taste-primitives', 'taste-controls', 'taste-learning', 'taste-evidence',
               'taste-profile', 'taste-vibes', 'taste-health', 'workflows', 'artwork')),
    ('/enrich', ('enrichment-conflicts', 'enrichment', 'workflows', 'artwork')),
    ('/setup', ('onboarding', 'local-music', 'workflows', 'artwork', 'setup')),
    ('/mcp', ('mcp-guide', 'artwork')),
    ('/charts', ('library-controls', 'library', 'library-tables', 'charts', 'artwork',
                'listening-analytics', 'listening-editorial')),
    ('/schema-admin', ('artwork', 'schema-admin')),
    ('/model-admin', ('artwork', 'model-admin')),
)


def test_page_sections_preserve_full_stylesheet_cascade(page, live_app, pytestconfig):
    page.route('https://**', lambda route: route.abort())
    output = Path(pytestconfig.getoption('output')) / 'styles'
    output.mkdir(parents=True, exist_ok=True)
    for path, features in SECTION_CASCADE_PAGES:
        page.goto(live_app + path)
        expect(page.locator('#app-page')).to_be_visible()
        if path == '/enrich':
            # The provider fragment loads separately. Compare the completed chart
            # on both sides instead of measuring its arrival as a CSS difference.
            expect(page.locator('#enrich-provider-chart .enrich-provider-legend')).to_be_visible()
            expect(page.locator('#enrich-provider-chart.htmx-settling')).to_have_count(0)
        elif path == '/taste':
            expect(page.locator('.taste-overview-cards')).to_be_visible()
        elif path == '/model-admin':
            expect(page.locator('#mm-canvas')).to_have_attribute('data-settled', 'true')
        # This tests section isolation in the current bundle, not historical styling.
        reference = '\n'.join(styles(name)
                              for name in (*SHARED, *features, *TRAILING))
        differences = page.evaluate('''async reference => {
          await document.fonts.ready;
          document.getAnimations().forEach(animation => animation.pause());
          const bundle = [...document.styleSheets].find(sheet => sheet.href?.includes('/app-styles.css'));
          const properties = ['display', 'position', 'color', 'backgroundColor', 'fontFamily', 'fontSize',
            'fontWeight', 'lineHeight', 'letterSpacing', 'padding', 'margin', 'gap', 'border',
            'borderRadius', 'width', 'height', 'maxWidth', 'minWidth', 'overflow', 'gridTemplateColumns',
            'alignItems', 'justifyContent', 'boxShadow', 'content'];
          const elements = [...document.querySelectorAll('body, body *')]
            .filter(el => el.getClientRects().length && !el.closest('script, style'));
          // The maps continually write inline geometry. Compare the same DOM state
          // on both sides, rather than comparing successive animation frames.
          const inline = elements.map(el => el.getAttribute('style'));
          const snapshot = () => {
            elements.forEach((el, i) => inline[i] === null ? el.removeAttribute('style') : el.setAttribute('style', inline[i]));
            return elements.map(el => ['', '::before', '::after'].map(pseudo => {
            const style = getComputedStyle(el, pseudo || null);
            return Object.fromEntries(properties.map(key => [key, style[key]]));
            }));
          };
          const sheet = document.createElement('style'); sheet.textContent = reference;
          bundle.disabled = true; document.head.append(sheet);
          await document.fonts.ready;
          const before = snapshot();
          sheet.remove(); bundle.disabled = false;
          await document.fonts.ready;
          const after = snapshot(), differences = [];
          const same = (key, left, right) => {
            if (left === right) return true;
            // Used dimensions can differ by serialization/rounding below a tenth
            // of a CSS pixel. Keep every non-geometric property exact.
            return ['width', 'height'].includes(key) &&
              /^-?[0-9]+(?:[.][0-9]+)?px$/.test(left) && /^-?[0-9]+(?:[.][0-9]+)?px$/.test(right) &&
              Math.abs(parseFloat(left) - parseFloat(right)) < .05;
          };
          before.forEach((styles, index) => styles.forEach((style, pseudo) => {
            for (const key of properties) if (!same(key, style[key], after[index][pseudo][key]))
              differences.push({element: elements[index].outerHTML.slice(0, 200),
                pseudo, property: key, before: style[key], after: after[index][pseudo][key]});
          }));
          return differences;
        }''', reference)
        (output / (path.strip('/') + '.json')).write_text(json.dumps(differences, indent=2))
        assert not differences, (path, json.dumps(differences[:30], indent=2))
