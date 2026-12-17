"""Inspect the force canvas, model chains, popup navigation and wheel zoom."""
from pathlib import Path
from statistics import median

import pytest
from playwright.sync_api import expect

from tests.browser.chart_canvas import check_canvas_recolor
from yt_playlist.composition import updatecheck


PROBE = Path(__file__).with_name('model_admin_probe.js').read_text()


@pytest.fixture(autouse=True)
def development_build(monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '1.0.0.dev1')


def inspect(page, action, **arguments):
    return page.evaluate(PROBE, {'action': action, **arguments})


def wait_for(page, action, *, timeout=10.0, **arguments):
    import time

    # Playwright's wait_for_function treats returned Promises as truthy without
    # awaiting them. Poll via page.evaluate (which awaits Promises) for async
    # probes like stableView, and wait_for_function for synchronous predicates.
    if action in ('stableView', 'frame'):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if inspect(page, action, **arguments):
                return
            page.wait_for_timeout(20)
        raise AssertionError(f'Timed out waiting for model-admin probe {action!r}')
    page.wait_for_function(PROBE, arg={'action': action, **arguments}, timeout=timeout * 1000)


def settled(page):
    expect(page.locator('#mm-canvas')).to_have_attribute('data-settled', 'true')


def canvas_node(page, identity):
    return inspect(page, 'position', id=identity)


def click_node(page, identity):
    point = canvas_node(page, identity)
    page.mouse.move(point['x'], point['y'])
    # Canvas hit testing follows the pointer on the animation frame.
    inspect(page, 'frame')
    page.mouse.click(point['x'], point['y'])


def visible_ids(page):
    return inspect(page, 'ids')


def test_joint_vibe_explanation_and_reference_controls(live_app, page):
    page.set_viewport_size({'width': 1440, 'height': 1050})
    page.goto(live_app + '/model-admin#joint-vibe')
    panel = page.get_by_role('dialog', name='Vibe artist evidence rule', exact=True)
    expect(panel).to_be_visible()
    example = panel.get_by_role('figure', name='Example of how this model works')
    expect(example).to_be_visible()
    expect(example.get_by_role('listitem')).to_have_count(3)
    expect(panel.get_by_text('Not tied to listening time', exact=True)).to_be_visible()
    expect(panel.locator('.mm-definition')).to_contain_text('Without a sampled artist match, the score stays unknown')
    expect(panel.locator('.mm-definition')).to_contain_text('Direct audio takes priority')
    expect(panel.locator('.mm-caveat')).to_contain_text('Vibe fit and confidence are separate')

    references = panel.locator('.mm-sources')
    expect(references.locator('p')).not_to_be_visible()
    references.get_by_text('Implementation references', exact=True).click()
    expect(references.locator('p')).to_be_visible()
    expect(references).to_contain_text('src/yt_playlist/rec/vibe_heuristic.py')
    assert panel.evaluate('(element) => element.scrollWidth <= element.clientWidth')

    panel.get_by_role('region', name='Inputs from').locator('[data-inspect="vibe-relax"]').click()
    specialist = page.get_by_role('dialog', name='Relax specialist', exact=True)
    expect(specialist).to_be_visible()
    specialist.get_by_role('region', name='Used by').locator('[data-inspect="joint-vibe"]').click()
    expect(panel).to_be_visible()
    panel.get_by_role('region', name='Used by').locator('[data-inspect="musical-profile"]').click()
    profile = page.get_by_role('dialog', name='Musical character profile', exact=True)
    expect(profile).to_be_visible()
    profile.get_by_role('region', name='Inputs from').locator('[data-inspect="joint-vibe"]').click()
    panel.get_by_role('button', name='Focus this flow', exact=True).click()
    expect(panel).not_to_be_visible()
    expect(page.get_by_label('Focus connections', exact=True)).to_be_checked()
    expect(page.locator('#model-map')).to_have_attribute('data-selected', 'joint-vibe')


def model_map_overview_bounds(page, width):
    bounds = page.locator('#mm-canvas').bounding_box()
    assert bounds['x'] == 216
    assert bounds['x'] + bounds['width'] == width
    assert bounds['y'] < 120 and bounds['y'] + bounds['height'] == 1050
    assert not inspect(page, 'viewport')['overflowX']
    assert not inspect(page, 'viewport')['overflowY']
    layers = [canvas_node(page, layer) for layer in ('now', 'session', 'recent', 'durable')]
    assert all(layer['y'] == pytest.approx(layers[0]['y']) for layer in layers)
    assert all(layer['width'] >= 126 for layer in layers)
    assert layers[0]['x'] - layers[0]['width'] / 2 >= bounds['x']
    assert layers[-1]['x'] + layers[-1]['width'] / 2 <= width
    assert all(right['x'] - left['x'] > (left['width'] + right['width']) / 2
               for left, right in zip(layers, layers[1:]))
    assert inspect(page, 'visibleConnections')
    return bounds


def test_force_graph_popup_tracing_filters_and_wheel(live_app, page, request):
    import time

    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)
    page.on('response', lambda response: errors.append(f'{response.status} {response.url}')
            if response.status >= 400 else None)
    destination = Path(request.config.getoption('output'))
    page.set_viewport_size({'width': 1920, 'height': 1050})
    page.goto(live_app + '/playlists')
    page.get_by_role('button', name='Tools', exact=True).click()
    expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
    audit = page.locator('.tools-pop').get_by_role('link', name='Audit', exact=True)
    expect(audit).to_be_visible()
    page.screenshot(path=destination / 'model-map-discovery-menu-1920.png')
    audit.click()
    settled(page)
    wait_for(page, 'stableView')
    model_map_overview_bounds(page, 1920)
    # Also check the layout as seen with the browser's real frame rate.
    overview = inspect(page, 'topology')
    assert not overview['overlaps'], overview['overlaps']
    assert min(overview['gaps']) > 0 and min(overview['feedbackGaps']) > 0
    page.screenshot(path=str(destination / 'model-force-1920.png'))

    width = 1440
    page.set_viewport_size({'width': width, 'height': 1050})
    # Allow all 90 layout frames before the renderer's 2.5 s wall-clock
    # cutoff, even when other Chromium workers are competing for CPU.
    page.clock.install()
    page.clock.pause_at(time.time() + 60)
    page.goto(live_app + '/model-admin')
    root = page.locator('#model-map')
    expect(root.locator('canvas')).to_have_count(1)
    page.clock.run_for(1600)
    page.clock.resume()
    settled(page)
    wait_for(page, 'stableView')
    first = canvas_node(page, 'now')
    page.mouse.click(first['x'], first['y'])
    popup = page.get_by_role('dialog', name='NOW session evidence', exact=True)
    expect(popup).to_be_visible()
    for layer in ('listening-evidence', 'choices', 'session'):
        expect(popup.locator(f'[data-inspect="{layer}"]')).to_be_visible()
    expect(popup.locator('[data-inspect="durable"], [data-inspect="recent"]')).to_have_count(0)
    page.keyboard.press('Escape')
    empty = inspect(page, 'background')
    page.mouse.click(empty['x'], empty['y'])
    bounds = model_map_overview_bounds(page, width)
    expect(root.locator('.mm-totals, .mm-inspector, .mm-column-heads')).to_have_count(0)
    initial_view = inspect(page, 'view')
    page.mouse.move(30, 30)
    page.screenshot(path=str(destination / f'model-force-{width}.png'))

    # The model branches outside the time layer row run left to right.
    layout = inspect(page, 'topology')
    assert min(layout['gaps']) > 80, [item for item in layout['gapEdges'] if item[2] <= 80]
    feedback_count = page.locator('#mm-data').evaluate(
        'node => JSON.parse(node.textContent).edges.filter(edge => edge.feedback).length')
    assert len(layout['feedbackGaps']) == feedback_count and min(layout['feedbackGaps']) > 80
    assert not layout['overlaps'], [(left, right, canvas_node(page, left), canvas_node(page, right))
                                    for left, right in layout['overlaps']]
    assert median(layout['features']) > median(layout['modelColumns'])
    areas = inspect(page, 'featureAreas')
    assert [area['title'] for area in areas] == [
        'Home & listening', 'Discovery & exploration', 'Albums', 'Playlists',
        'Library & onboarding', 'Taste & history', 'Backend']
    assert all(not area['hidden'] and area['members'] for area in areas)
    assert all(node['contained'] for area in areas for node in area['members'])
    routing = inspect(page, 'featureRouting')
    assert not any(routing.values()), routing
    for above, below in zip(areas, areas[1:]):
        assert max(node['bottom'] for node in above['members']) < min(node['top'] for node in below['members']), (
            above['members'], below['members'])
    for producer, feature in (('mix-tape-preparation', 'mixtapes'), ('on-air-ranker', 'on-air'),
                              ('revisit-preparation', 'revisit'),
                              ('prepared-track-selections', 'track-discovery'),
                              ('prepared-artist-selections', 'artist-discovery'),
                              ('road-trip-allocation', 'road-trip'), ('prepared-album-candidates', 'albums')):
        source, consumer = canvas_node(page, producer), canvas_node(page, feature)
        assert abs(source['y'] - consumer['y']) < 2 * consumer['height'], (producer, feature, source, consumer)
    revisit, preparer = canvas_node(page, 'revisit'), canvas_node(page, 'revisit-preparation')
    assert revisit['y'] < canvas_node(page, 'tv')['y']
    assert revisit['x'] - preparer['x'] < 2 * revisit['width'], (preparer, revisit)
    assert median(s['parent'] for s in layout['satellites']) < median(median(s['others']) for s in layout['satellites'])
    root.locator('.mm-color-key summary').click()
    expect(root.locator('.mm-color-key [data-mm-group]')).to_have_count(8)
    page.screenshot(path=str(destination / f'model-force-colors-{width}.png'))
    root.locator('.mm-color-key summary').click()

    feature = inspect(page, 'nodePaint', id='on-air')
    backend = inspect(page, 'nodePaint', id='model-maintenance')
    model = inspect(page, 'nodePaint', id='musicnn')
    assert feature['fill'] == backend['fill'] != model['fill']
    assert len({feature['outline'], backend['outline'], model['outline']}) == 3
    assert feature['fill'] != feature['outline'] and backend['fill'] != backend['outline']
    assert feature['caption'] == 'FEATURE' and backend['caption'] == 'BACKEND'
    root.get_by_role('button', name='Fit graph', exact=True).click()
    wait_for(page, 'stableView')
    point = canvas_node(page, 'musicnn')
    page.mouse.move(point['x'], point['y'])
    expect(root).to_have_attribute('data-selected', 'musicnn')
    # Tracing must stay visibly active through every hop to its consumers.
    for source, target in [('musicnn', 'vibe-release'), ('vibe-release', 'vibe-feedback'),
                           ('musicnn', 'vibe-feedback'),
                           ('vibe-release', 'musical-profile'), ('musical-profile', 'content'),
                           ('musical-profile', 'artist-content'),
                           ('musical-profile', 'groups'), ('groups', 'group-choice'),
                           ('group-choice', 'mix-tape-preparation'), ('mix-tape-preparation', 'mixtapes'),
                           ('musical-profile', 'vibe-intensity'),
                           ('vibe-intensity', 'on-air-ranker')]:
        assert inspect(page, 'linkPaint', id=source, expected=target)['alpha'] > .3
    musicnn = canvas_node(page, 'musicnn')['x']
    feedback = canvas_node(page, 'vibe-feedback')['x']
    assert canvas_node(page, 'audio-descriptors')['x'] < feedback
    for vibe in ('relax', 'focus', 'cruise', 'energize', 'uplift', 'release'):
        assert musicnn < canvas_node(page, 'vibe-' + vibe)['x'] < feedback
    page.screenshot(path=str(destination / f'model-force-full-trace-{width}.png'))
    point = canvas_node(page, 'ytm-related-artists')
    page.mouse.move(point['x'], point['y'])
    expect(root).to_have_attribute('data-selected', 'ytm-related-artists')
    assert inspect(page, 'linkPaint', id='ytm-related-artists', expected='related-artists')['alpha'] >= .8
    for feature in ('artist-discovery-ranker', 'completion', 'road-trip-ranker', 'onboarding'):
        assert inspect(page, 'linkPaint', id='related-artists', expected=feature)['alpha'] >= .8
    for source, target in [('artist-discovery-ranker', 'discovered-artists'),
                           ('discovered-artists', 'prepared-artist-selections'),
                           ('prepared-artist-selections', 'artist-discovery'),
                           ('road-trip-ranker', 'road-trip-allocation'),
                           ('road-trip-allocation', 'road-trip')]:
        assert inspect(page, 'linkPaint', id=source, expected=target)['alpha'] > .3
    page.screenshot(path=str(destination / f'model-force-artist-ensemble-{width}.png'))

    for ranker, consumers in (
        ('track-neighbor-ranker', ('similar-songs',)),
        ('cluster-expansion', ('clusters',)),
        ('playlist-sequencing', ('mix-tape-preparation', 'road-trip-allocation', 'clusters', 'on-air-ranker')),
    ):
        point = canvas_node(page, ranker)
        page.mouse.move(point['x'], point['y'])
        expect(root).to_have_attribute('data-selected', ranker)
        for consumer in consumers:
            assert inspect(page, 'linkPaint', id=ranker, expected=consumer)['alpha'] >= .8

    for identity, paths in (
        ('provider-radio', (
            ('provider-radio', 'discovery-intake', 'discovered-track-pool', 'content',
             'personalized-track-scoring', 'fresh-ranker', 'prepared-fresh-pool',
             'mix-tape-preparation', 'mixtapes'),
            ('prepared-fresh-pool', 'prepared-track-selections', 'track-discovery'),
            ('prepared-fresh-pool', 'prepared-radio-pools', 'on-air-ranker', 'on-air'),
        )),
        ('ranked-library-pools', (
            ('listening-evidence', 'ranked-library-pools', 'mix-tape-preparation', 'mixtapes'),
            ('ranked-library-pools', 'prepared-radio-pools', 'on-air-ranker', 'on-air'),
            ('ranked-library-pools', 'tv-video-preparation'),
            ('ranked-library-pools', 'prepared-vibe-fresh-pool'),
        )),
        ('revisit', (('listening-evidence', 'revisit-preparation', 'revisit'),)),
    ):
        point = canvas_node(page, identity)
        page.mouse.move(point['x'], point['y'])
        expect(root).to_have_attribute('data-selected', identity)
        for path in paths:
            for source, target in zip(path, path[1:]):
                assert inspect(page, 'linkPaint', id=source, expected=target)['alpha'] > .3

    point = canvas_node(page, 'choice-response')
    page.mouse.move(point['x'], point['y'])
    expect(root).to_have_attribute('data-selected', 'choice-response')
    assert inspect(page, 'linkPaint', id='choice-response', expected='choices')['alpha'] >= .8
    for source, target in [('choices', 'contexts'), ('choices', 'now'), ('now', 'session'),
                           ('session', 'recent'), ('recent', 'durable')]:
        assert inspect(page, 'linkPaint', id=source, expected=target)['alpha'] > .3
    page.screenshot(path=str(destination / f'model-force-choice-attribution-{width}.png'))

    point = canvas_node(page, 'recent')
    page.mouse.move(point['x'], point['y'])
    expect(root).to_have_attribute('data-selected', 'recent')
    for feature in ('durable', 'prepared-artist-selections', 'stories'):
        assert inspect(page, 'linkPaint', id='recent', expected=feature)['alpha'] >= .8
    page.screenshot(path=str(destination / f'model-force-recent-{width}.png'))

    radio = canvas_node(page, 'on-air')
    page.mouse.move(radio['x'], radio['y'])
    expect(root).to_have_attribute('data-selected', 'on-air')
    for source, target in [('ranked-library-pools', 'prepared-radio-pools'),
                           ('prepared-fresh-pool', 'prepared-radio-pools'),
                           ('vibe-intensity', 'prepared-radio-pools'),
                           ('metadata', 'prepared-radio-pools'),
                           ('ppr', 'prepared-radio-pools'),
                           ('prepared-radio-pools', 'on-air-ranker'),
                           ('on-air-session-inputs', 'on-air-ranker'),
                           ('playlist-sequencing', 'on-air-ranker'),
                           ('on-air-ranker', 'on-air')]:
        assert inspect(page, 'linkPaint', id=source, expected=target)['alpha'] > .3
    page.screenshot(path=str(destination / f'model-force-on-air-{width}.png'))

    tv = canvas_node(page, 'tv')
    motion = canvas_node(page, 'video-motion')
    queue = canvas_node(page, 'tv-queue-selection')
    video_pool = canvas_node(page, 'published-video-pool')
    assert motion['x'] < queue['x'] < tv['x']
    assert motion['y'] + motion['height'] / 2 < min(video_pool['y'], queue['y'], tv['y'])
    assert queue['y'] - motion['y'] < 1.5 * queue['width']
    page.mouse.move(tv['x'], tv['y'])
    expect(root).to_have_attribute('data-selected', 'tv')
    for source, target in [('contexts', 'personalized-track-scoring'),
                           ('listener-affinity', 'ranked-library-pools'),
                           ('personalized-track-scoring', 'fresh-ranker'),
                           ('fresh-ranker', 'prepared-fresh-pool'),
                           ('ranked-library-pools', 'tv-video-preparation'),
                           ('prepared-fresh-pool', 'tv-video-preparation'),
                           ('prepared-vibe-fresh-pool', 'tv-video-preparation'),
                           ('tv-video-preparation', 'published-video-pool'),
                           ('published-video-pool', 'tv-queue-selection'),
                           ('video-motion', 'tv-queue-selection'), ('tv-queue-selection', 'tv')]:
        assert inspect(page, 'linkPaint', id=source, expected=target)['alpha'] > .3
    page.screenshot(path=str(destination / f'model-force-tv-{width}.png'))

    point = canvas_node(page, 'road-trip')
    page.mouse.move(point['x'], point['y'])
    expect(root).to_have_attribute('data-selected', 'road-trip')
    for source, target in [('contexts', 'personalized-track-scoring'),
                           ('cold-projection', 'personalized-track-scoring'),
                           ('personalized-track-scoring', 'road-trip-ranker'),
                           ('road-trip-ranker', 'road-trip-allocation'),
                           ('road-trip-allocation', 'road-trip')]:
        assert inspect(page, 'linkPaint', id=source, expected=target)['alpha'] > .3
    page.screenshot(path=str(destination / f'model-force-road-trip-{width}.png'))

    point = canvas_node(page, 'choice-response')
    page.mouse.move(point['x'], point['y'])
    expect(root).to_have_attribute('data-selected', 'choice-response')
    for source in ('mixtapes', 'albums', 'on-air', 'listening-evidence'):
        assert inspect(page, 'linkPaint', id=source, expected='choice-response')['alpha'] >= .8
    page.screenshot(path=str(destination / f'model-force-choice-feedback-{width}.png'))
    click_node(page, 'choice-response')
    attribution = page.get_by_role('dialog', name='Choice outcome attribution', exact=True)
    expect(attribution).to_contain_text('zero preference weight')
    expect(attribution).to_contain_text('Missing outcomes remain unknown')
    assert set(attribution.locator('.mm-period').all_text_contents()) == {'NOW', 'TODAY', 'RECENT', 'PERMANENT'}
    for source in ('mixtapes', 'albums', 'on-air', 'listening-evidence'):
        expect(attribution.get_by_role('region', name='Inputs from').locator(f'[data-inspect="{source}"]')).to_be_visible()
    page.screenshot(path=str(destination / f'model-force-choice-details-{width}.png'))
    page.keyboard.press('Escape')
    for node, title in (('listening-evidence', 'Listening evidence'),
                        ('choices', 'Deliberate-choice interests')):
        click_node(page, node)
        details = page.get_by_role('dialog', name=title, exact=True)
        details.get_by_text('Implementation references', exact=True).click()
        source = details.get_by_text('src/yt_playlist/library/listening_window.py', exact=True)
        source.scroll_into_view_if_needed()
        expect(source).to_be_in_viewport()
        page.screenshot(path=str(destination / f'model-force-{node}-sources-{width}.png'))
        page.keyboard.press('Escape')
    root.get_by_role('button', name='Reset', exact=True).click()
    settled(page)
    wait_for(page, 'reset', expected=initial_view)
    root.get_by_role('button', name='Fit graph', exact=True).click()
    wait_for(page, 'stableView')

    point = canvas_node(page, 'contexts')
    page.mouse.move(point['x'], point['y'])
    expect(root).to_have_attribute('data-selected', 'contexts')
    expect(root.locator('.mm-hover strong')).to_have_text('Separate taste contexts')
    expect(page.get_by_role('dialog')).to_have_count(0)
    page.screenshot(path=str(destination / f'model-force-hover-{width}.png'))

    # Wheel zoom belongs to the canvas and keeps the document stationary.
    old_zoom = inspect(page, 'zoom')
    old_areas = inspect(page, 'featureAreas')
    page.mouse.move(bounds['x'] + bounds['width'] / 2, bounds['y'] + bounds['height'] / 2)
    page.mouse.wheel(0, -450)
    wait_for(page, 'zoomed', zoom=old_zoom)
    inspect(page, 'frame')
    zoomed_areas = inspect(page, 'featureAreas')
    assert zoomed_areas[0]['width'] > old_areas[0]['width']
    assert all(node['contained'] for area in zoomed_areas for node in area['members'])
    assert inspect(page, 'viewport')['scrollY'] == 0
    page.wait_for_timeout(400)  # d3 completes a wheel gesture 150ms after its last event.
    wait_for(page, 'stableView')
    origin = inspect(page, 'origin')
    background = inspect(page, 'background')
    page.mouse.move(background['x'], background['y'])
    inspect(page, 'frame')
    page.mouse.down()
    page.mouse.move(background['x'] - 80, background['y'] + 50, steps=8)
    page.mouse.up()
    shifted = inspect(page, 'origin')
    assert abs(shifted['x'] - origin['x']) > 50
    root.get_by_role('button', name='Fit graph', exact=True).click()
    wait_for(page, 'stableView')
    page.screenshot(path=str(destination / f'model-force-overview-{width}.png'))
    click_node(page, 'track-svd')
    popup = page.get_by_role('dialog', name='Track co-occurrence · SVD', exact=True)
    expect(popup).to_be_visible()
    expect(popup.locator('dt')).to_have_text([
        'Predicts or represents', 'Data & evidence', 'Maintenance & grooming', 'Time horizon'])
    page.screenshot(path=str(destination / f'model-force-popup-{width}.png'))
    popup.locator('[data-inspect="contexts"]').click()
    expect(page.get_by_role('dialog', name='Separate taste contexts', exact=True)).to_be_visible()
    page.keyboard.press('Escape')
    expect(root.locator('#mm-dialog')).not_to_be_visible()
    expect(root.locator('#mm-canvas')).to_be_focused()

    click_node(page, 'track-svd')
    page.get_by_role('button', name='Focus this flow', exact=True).click()
    settled(page)
    filtered_areas = inspect(page, 'featureAreas')
    assert all(area['hidden'] == (not area['members']) for area in filtered_areas)
    before = visible_ids(page)
    assert {'track-svd', 'relationship-baskets', 'contexts'} <= set(before) and 'deepseek' not in before
    point = canvas_node(page, 'contexts')
    page.mouse.move(point['x'], point['y'])
    assert visible_ids(page) == before  # Hover does not rearrange the focused graph.
    page.screenshot(path=str(destination / f'model-force-focused-{width}.png'))

    root.get_by_role('button', name='Reset', exact=True).click()
    root.get_by_label('Find a model or feature').fill('DeepSeek')
    root.locator('#mm-results').get_by_role('button', name='DeepSeek album descriptions', exact=False).click()
    expect(root.locator('#mm-dialog')).to_contain_text('Outside the taste stack')
    root.locator('#mm-dialog [data-inspect="album-notes"]').click()
    expect(page.get_by_role('dialog', name='Album notes', exact=True)).to_be_visible()
    expect(page).to_have_url(live_app + '/model-admin#album-notes')
    page.get_by_role('button', name='Close model details', exact=True).click()
    root.get_by_role('button', name='Reset', exact=True).click()
    settled(page)
    wait_for(page, 'reset', expected=initial_view)
    wait_for(page, 'stableView')
    camera = inspect(page, 'view')
    root.get_by_label('Time layer', exact=True).select_option('now')
    assert 'now' in visible_ids(page) and 'deepseek' not in visible_ids(page)
    settled(page)
    wait_for(page, 'stableView')
    after = inspect(page, 'view')
    assert after['zoom'] == pytest.approx(camera['zoom'], abs=.001)
    assert after['center'] == pytest.approx(camera['center'], abs=.01)
    root.get_by_label('Find a model or feature').fill('no model has this name')
    expect(root.locator('.mm-empty')).to_be_visible()
    assert all(area['hidden'] for area in inspect(page, 'featureAreas'))
    root.get_by_role('button', name='Reset', exact=True).click()
    expect(root.locator('.mm-empty')).to_be_hidden()
    assert page.locator('img').evaluate_all('images => images.every(image => image.complete && image.naturalWidth > 0)')
    assert errors == []


def test_feature_preparation_and_trace_depth(live_app, page):
    page.set_viewport_size({'width': 1440, 'height': 1050})
    page.goto(live_app + '/model-admin#provider-radio')
    root = page.locator('#model-map')
    root.get_by_role('button', name='Close model details').click()
    settled(page)
    wait_for(page, 'stableView')
    expect(root.locator('.mm-trace-key')).to_be_visible()
    legend = root.locator('.mm-legend').bounding_box()
    assert legend['x'] + legend['width'] < root.locator('.mm-zoom').bounding_box()['x']
    chain = ('provider-radio', 'discovery-intake', 'discovered-track-pool', 'content', 'personalized-track-scoring')
    paint = [inspect(page, 'linkPaint', id=source, expected=target) for source, target in zip(chain, chain[1:])]
    assert len({link['color'] for link in paint}) == 4
    for nearer, farther in zip(paint, paint[1:]):
        assert nearer['width'] > farther['width']
        assert nearer['alpha'] > farther['alpha']
    assert inspect(page, 'linkPaint', id='video-motion', expected='tv-queue-selection')['alpha'] < paint[-1]['alpha']

    routing = inspect(page, 'featureRouting')
    assert not any(routing.values()), routing
    for producer, downstream in (
        ('mix-tape-preparation', 'mixtapes'),
        ('prepared-radio-pools', 'on-air-ranker'), ('on-air-ranker', 'on-air'),
        ('published-video-pool', 'tv-queue-selection'), ('tv-queue-selection', 'tv'),
        ('audio-descriptors', 'vibe-feedback'), ('revisit-preparation', 'revisit'),
        ('prepared-track-selections', 'track-discovery'), ('artist-discovery-ranker', 'discovered-artists'),
        ('discovered-artists', 'prepared-artist-selections'),
        ('prepared-artist-selections', 'artist-discovery'), ('road-trip-ranker', 'road-trip-allocation'),
        ('road-trip-allocation', 'road-trip'), ('cluster-expansion', 'clusters'), ('cluster-connections', 'clusters'),
        ('track-neighbor-ranker', 'similar-songs'), ('album-ranker', 'prepared-album-candidates'),
        ('prepared-album-candidates', 'albums'), ('deepseek', 'album-notes'),
    ):
        source, target = canvas_node(page, producer), canvas_node(page, downstream)
        assert 0 < target['x'] - source['x'] < source['width'] + 1.6 * target['width'], (producer, downstream)
        assert abs(source['y'] - target['y']) < 2.5 * target['height'], (producer, downstream)


def test_force_graph_survives_navigation_and_keyboard_inspection(live_app, page):
    audit_bounds = []

    def record_audit_bounds():
        audit_bounds.append(page.locator('.audit-tabs').bounding_box())

    def open_tool(name):
        if not page.locator('.audit-tabs').count():
            tools = page.get_by_role('button', name='Tools', exact=True)
            if tools.get_attribute('aria-expanded') != 'true':
                tools.click()
            page.locator('.tools-pop').get_by_role('link', name='Audit', exact=True).click()
        page.locator('.audit-tabs').get_by_role('link', name=name, exact=True).click()
        tools = page.get_by_role('button', name='Tools', exact=True)
        expect(tools).to_have_attribute('aria-expanded', 'false')
        expect(page.locator('.tools-pop')).to_be_hidden()

    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/network')
    record_audit_bounds()
    inspect(page, 'rememberDocument')
    open_tool('Model map')
    expect(page.locator('#mm-canvas canvas')).to_have_count(1)
    settled(page)
    assert inspect(page, 'sameDocument')
    check_canvas_recolor(page.locator('#mm-canvas canvas'), '--surface-card')
    record_audit_bounds()
    open_tool('Schema map')
    expect(page.locator('#schema-map')).to_be_visible()
    record_audit_bounds()
    open_tool('Model map')
    page.get_by_label('Find a model or feature').fill('MusiCNN')
    page.keyboard.press('ArrowDown')
    page.keyboard.press('Enter')
    expect(page.get_by_role('dialog', name='MusiCNN', exact=True)).to_be_visible()
    page.keyboard.press('Escape')
    open_tool('Network')
    expect(page.get_by_role('heading', name='Network log', exact=True)).to_be_visible()
    record_audit_bounds()
    open_tool('Action Log')
    expect(page.get_by_role('heading', name='Action Log', exact=True)).to_be_visible()
    record_audit_bounds()
    assert all(abs(bounds[key] - audit_bounds[0][key]) <= 1
               for bounds in audit_bounds[1:] for key in ('x', 'y', 'width')), audit_bounds
    open_tool('Model map')
    expect(page.locator('#mm-canvas canvas')).to_have_count(1)
    page.get_by_label('Find a model or feature').fill('DeepSeek')
    page.keyboard.press('Enter')
    expect(page.get_by_role('dialog', name='DeepSeek album descriptions', exact=True)).to_be_visible()
    page.reload()
    expect(page.get_by_role('dialog', name='DeepSeek album descriptions', exact=True)).to_be_visible()
    page.keyboard.press('Escape')
    search = page.get_by_label('Find a model or feature')
    search.fill('Complete this playlist')
    search.press('Enter')
    completion = page.get_by_role('dialog', name='Complete a playlist', exact=True)
    expect(completion.get_by_text('Open a playlist and scroll to Complete this playlist.', exact=True)).to_be_visible()
    page.keyboard.press('Escape')
    search.fill('Comfort listening')
    page.locator('#mm-results').get_by_role('button', name='Ranked library pools').click()
    pools = page.get_by_role('dialog', name='Ranked library pools', exact=True)
    expect(pools).to_be_visible()
    for label in ('More in your wheelhouse', 'From your catalog', 'Comfort listening',
                  'Throwback, Time Flies and Recent Picks'):
        expect(pools.locator('.mm-definition')).to_contain_text(label)
    assert errors == []
