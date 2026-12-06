"""Rendered cluster heat distinguishes dense blocks from equally strong isolated pairs."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.liked_heatmap_support import canvas_pair_color, hover_canvas_pair


pytestmark = pytest.mark.browser


def test_cluster_heat_keeps_isolated_pairs_gray_and_stays_fixed_when_zoomed(store, page, request, monkeypatch):
    from yt_playlist.rec import taste_analysis

    rows = [(None, index, json.dumps({'name': f'Group {index}'}),
             100 if index <= 8 else 10 if index <= 28 else 1)
            for index in range(1, 33)]
    links = [(a, b, .9, .8) for a in range(1, 9) for b in range(a + 1, 9)
             if (a, b) != (1, 8)]
    links += [(a, b, .9, .008) for a in range(13, 21) for b in range(a + 1, 21)]
    links.append((29, 30, .9, .8))
    landscape = taste_analysis.liked_landscape(rows, family_labels={})
    graph = taste_analysis.liked_group_graph(
        landscape, [(row[1], row[2]) for row in rows], links)
    monkeypatch.setattr(taste_analysis, 'liked_landscape', lambda *args, **kwargs: landscape)
    monkeypatch.setattr(taste_analysis, 'liked_group_graph', lambda *args: graph)
    app = request.getfixturevalue('live_app')
    page.goto(app + '/taste#profile')
    visual = page.locator('.taste-liked-map')
    canvas = visual.locator('.taste-liked-heatmap-canvas')
    expect(canvas).to_have_attribute('data-layout-ready', 'true')
    expect(visual.locator('.taste-liked-heatmap-scale')).to_have_count(0)
    expect(visual.get_by_text('Sparse', exact=True)).to_have_count(0)
    expect(visual.get_by_text('Dense', exact=True)).to_have_count(0)
    order = json.loads(canvas.get_attribute('data-group-ids'))
    dense = [group for group in order if group <= 8]
    thin = [group for group in order if 13 <= group <= 20]
    samples = {}
    diagonal = canvas_pair_color(canvas, dense[3], dense[3])
    assert diagonal == [86, 166, 245, 255]
    assert visual.locator('.taste-liked-heatmap-same-key').evaluate(
        "el => getComputedStyle(el, '::before').backgroundColor") == 'rgb(86, 166, 245)'
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    visual.screenshot(path=output / 'cluster-heat-overview.png')
    for label, (left, right) in (('dense', dense[3:5]), ('isolated', (29, 30)), ('thin', thin[3:5])):
        hover_canvas_pair(page, canvas, left, right)
        expect(visual.locator('.taste-liked-heatmap-reading')).to_have_text('Resemblance: 90%')
        samples[label] = canvas_pair_color(canvas, left, right)
        red, green, blue, alpha = samples[label]
        if label == 'dense':
            assert red > 1.6 * green and green > 3 * blue and alpha == 255, samples
        else:
            assert blue >= red and alpha == 255, samples
        while visual.get_by_role('button', name='Zoom in', exact=True).is_enabled():
            visual.get_by_role('button', name='Zoom in', exact=True).click()
        canvas.evaluate('''async () => {
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        }''')
        assert canvas_pair_color(canvas, left, right) == samples[label]
        visual.screenshot(path=output / f'cluster-heat-{label}-zoomed.png')
        visual.get_by_role('button', name='Show all', exact=True).click()
        hover_canvas_pair(page, canvas, left, right)
        assert canvas_pair_color(canvas, left, right) == samples[label]
    hover_canvas_pair(page, canvas, 1, 8)
    expect(visual.locator('.taste-liked-heatmap-reading')).to_have_text('No comparison recorded')
    assert canvas_pair_color(canvas, 1, 8) != samples['dense']
    (output / 'cluster-heat-palette.json').write_text(json.dumps(samples, indent=2))
