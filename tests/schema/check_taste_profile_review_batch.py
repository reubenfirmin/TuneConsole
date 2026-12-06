"""Opt-in actual-library check of the complete Taste profile."""

from contextlib import closing
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path
from socket import socket

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from tests.liked_heatmap_support import (
    canvas_pair_color, hover_canvas_pair, position_card_below_header, assert_card_unobstructed,
    assert_comparison_readable,
)
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_profile_review_with_current_library(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip("Requires a private managed actual-library snapshot")
    monkeypatch.setattr(updatecheck, "_raw_version", lambda: "0.1.21.dev0")
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, lambda: {}, background_work=False)
        evidence = {}
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.route('**/bridge/status', lambda route: route.fulfill(json={
            'connected': True, 'now_playing': {
                'video_id': 'saved-song', 'title': 'Saved song', 'artist': 'Saved artist',
                'paused': True, 'source': {'kind': 'playlist', 'title': 'Saved playlist',
                                         'url': '/playlists/1'},
            },
        }))
        with socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(
                app, host="127.0.0.1", port=port, log_level="warning"))
            with LiveServer(server, sockets=[sock]):
                for width, height in ((1440, 900), (1024, 768), (1920, 1080)):
                    page.set_viewport_size({"width": width, "height": height})
                    if width == 1440:
                        page.goto(f"http://127.0.0.1:{port}/playlists", timeout=90000)
                        page.get_by_role('button', name='Tools', exact=True).click()
                        link = page.get_by_role('link', name='Taste model', exact=True)
                        expect(link).to_be_visible()
                        expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                        link.click()
                        page.get_by_role('tab', name='Taste profile', exact=True).click()
                    else:
                        page.goto(f"http://127.0.0.1:{port}/taste#profile", timeout=90000)
                    profile = page.locator(".taste-profile")
                    expect(profile).to_be_visible(timeout=90000)
                    liked = profile.locator(".taste-liked-map")
                    expect(liked.get_by_role("heading", name="Music groups", exact=True)).to_be_visible()
                    expect(liked.locator(".taste-liked-pair-chart, .taste-liked-pair-key")).to_have_count(0)
                    assert "possible pairs" not in liked.inner_text()
                    assert "music areas" not in liked.inner_text().lower()
                    assert "clusters" not in liked.inner_text().lower()
                    assert "connected graph" not in liked.inner_text().lower()
                    assert "evidence-weighted resemblance" not in liked.inner_text()
                    expect(liked.locator('.taste-liked-relations, .taste-liked-tail, .taste-liked-group .taste-liked-bars, .taste-liked-heatmap-note')).to_have_count(0)
                    expect(liked.locator('.taste-liked-heatmap-scale')).to_have_count(0)
                    expect(liked.get_by_text('Sparse', exact=True)).to_have_count(0)
                    expect(liked.get_by_text('Dense', exact=True)).to_have_count(0)
                    heatmap = liked.locator(".taste-liked-heatmap-canvas")
                    expect(heatmap).to_have_attribute("data-layout-ready", "true")
                    count = int(heatmap.get_attribute("data-group-count"))
                    assert count > 0
                    expect(heatmap.locator("*")).to_have_count(0)
                    graph = json.loads(liked.locator('[data-taste-liked-heatmap]').text_content())
                    likes = {node['id']: node['likes'] for node in graph['nodes'] if node['likes']}
                    Path(report_file(f'heatmap-data-{width}.json')).write_text(json.dumps(graph))
                    liked.screenshot(path=report_file(f"likes-{width}.png"))
                    measured = [(a, b, score) for a, b, score, support in graph['edges']
                                if a in likes and b in likes and a != b and support > 0]
                    palette_samples = {}
                    heat_coverage = {}
                    if width == 1440:
                        ordered = json.loads(heatmap.get_attribute('data-group-ids'))
                        positions = {group: index for index, group in enumerate(ordered)}
                        crossings = {tuple(sorted(edge[:2])): edge[2] * edge[3]
                                     for edge in graph['edges']}
                        # Inspect a wider surrounding patch independently of the
                        # renderer's kernel. Record the actual relationships
                        # behind the selected hot and gray regions.
                        def surrounding_signal(edge):
                            row, col = positions[edge[0]], positions[edge[1]]
                            neighbors = [crossings.get(tuple(sorted((a, b))), 0)
                                         for a in ordered[max(0, row - 4):row + 5]
                                         for b in ordered[max(0, col - 4):col + 5]
                                         if a != b and {a, b} != set(edge[:2])]
                            return {'supported_sum': sum(neighbors),
                                    'measured_neighbors': sum(value > 0 for value in neighbors),
                                    'possible_neighbors': len(neighbors)}

                        samples = heatmap.evaluate('''(el, edges) => {
                          const order = JSON.parse(el.dataset.groupIds), n = order.length;
                          const pixels = el.getContext('2d').getImageData(0, 0, el.width, el.height).data;
                          return edges.map(edge => {
                            const [a, b] = edge, row = order.indexOf(a), col = order.indexOf(b);
                            const x = Math.floor(el.width * (28 + (col + .5) * 544 / n) / 600);
                            const y = Math.floor(el.height * (28 + (row + .5) * 544 / n) / 600);
                            return {edge, rgba: [...pixels.slice(4 * (y * el.width + x), 4 * (y * el.width + x) + 4)]};
                          });
                        }''', [edge for edge in graph['edges']
                               if edge[0] in likes and edge[1] in likes])
                        heat_coverage = heatmap.evaluate('''(el, edges) => {
                          const order = JSON.parse(el.dataset.groupIds), n = order.length;
                          const positions = new Map(order.map((id, i) => [id, i]));
                          const weights = new Float64Array(n * n);
                          const pairs = edges.filter(([a, b, , support]) => a !== b && support > 0
                            && positions.has(a) && positions.has(b));
                          for (const [a, b, likeness, support] of pairs) {
                            const row = positions.get(a), col = positions.get(b);
                            weights[row * n + col] = weights[col * n + row] = likeness * support;
                          }
                          const heat = tasteLikedClusterHeat(weights, n);
                          return {measured_pairs: pairs.length,
                            heated_pairs: pairs.filter(([a, b]) =>
                              heat[positions.get(a) * n + positions.get(b)] > 0).length};
                        }''', graph['edges'])
                        # Measure the delivered pixels as well as heat activation;
                        # tiny blends alone must not satisfy the visual correction.
                        heat_coverage['orange_pairs'] = sum(
                            red > 1.3 * green and green > blue
                            for sample in samples
                            for red, green, blue, _ in [sample['rgba']])
                        heat_coverage['heated_fraction'] = (
                            heat_coverage['heated_pairs'] / heat_coverage['measured_pairs'])
                        heat_coverage['orange_fraction'] = (
                            heat_coverage['orange_pairs'] / heat_coverage['measured_pairs'])
                        Path(report_file('heat-coverage.json')).write_text(json.dumps(heat_coverage, indent=2))
                        assert .1 <= heat_coverage['heated_fraction'] <= .2, heat_coverage
                        assert .1 <= heat_coverage['orange_fraction'] <= .2, heat_coverage
                        diagonal = canvas_pair_color(heatmap, ordered[0], ordered[0])
                        assert diagonal == [86, 166, 245, 255]
                        assert liked.locator('.taste-liked-heatmap-same-key').evaluate(
                            "el => getComputedStyle(el, '::before').backgroundColor") == 'rgb(86, 166, 245)'
                        hot = max(samples, key=lambda sample: sample['rgba'][0] - sample['rgba'][2])
                        gray = min((sample for sample in samples
                                    if sample['rgba'][2] >= sample['rgba'][0]
                                    and sample['edge'][2] >= .8 and sample['edge'][3] > .01),
                                   key=lambda sample: surrounding_signal(sample['edge'])['supported_sum'])
                        assert surrounding_signal(hot['edge'])['supported_sum'] > surrounding_signal(gray['edge'])['supported_sum']
                        names = {node['id']: node['name'] for node in graph['nodes']}
                        for label, sample in (('hot', hot), ('gray', gray)):
                            edge = sample['edge']
                            hover_canvas_pair(page, heatmap, edge[0], edge[1])
                            while liked.get_by_role('button', name='Zoom in', exact=True).is_enabled():
                                liked.get_by_role('button', name='Zoom in', exact=True).click()
                            heatmap.evaluate('''async () => {
                              await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                            }''')
                            rgba = canvas_pair_color(heatmap, edge[0], edge[1])
                            palette_samples[label] = {
                                'groups': [names[edge[0]], names[edge[1]]],
                                'resemblance': edge[2], 'support': edge[3], 'rgba': rgba,
                                'surrounding_relationships': surrounding_signal(edge),
                            }
                            red, green, blue, _alpha = rgba
                            if label == 'hot':
                                assert red > 1.6 * green and green > 3 * blue, palette_samples
                            else:
                                assert blue >= red, palette_samples
                            position_card_below_header(liked.locator('.taste-liked-group'))
                            liked.locator('.taste-liked-group').screenshot(
                                path=report_file(f'cluster-heat-{label}-{width}.png'))
                            liked.get_by_role('button', name='Show all', exact=True).click()
                    left, right, expected_score = measured[0]
                    hover_canvas_pair(page, heatmap, left, right)
                    # Intl.NumberFormat rounds ties upwards; Python's default
                    # format uses ties-to-even (84.25 would become 84.2).
                    displayed_score = format(Decimal(str(100 * expected_score)).quantize(
                        Decimal('.1'), rounding=ROUND_HALF_UP), 'f').removesuffix('0').removesuffix('.')
                    expect(liked.locator(".taste-liked-heatmap-reading")).to_have_text(
                        f'Resemblance: {displayed_score}%')
                    panel = liked.locator('.taste-liked-group')
                    panel.scroll_into_view_if_needed()
                    assert panel.bounding_box()['height'] < height
                    assert panel.evaluate('el => el.scrollHeight <= el.clientHeight + 1')
                    comparisons = liked.locator('.taste-liked-comparisons')
                    comparisons.evaluate('el => el.scrollTop = 0')
                    assert_comparison_readable(comparisons.get_by_role('button').first)
                    assert comparisons.evaluate('el => el.scrollHeight > el.clientHeight')
                    expect(comparisons).to_have_css('scrollbar-width', 'thin')
                    assert comparisons.evaluate('el => getComputedStyle(el).scrollbarColor') != 'auto'
                    comparisons.evaluate('el => el.scrollTop = el.scrollHeight')
                    comparisons.get_by_role('button').last.click()
                    expect(comparisons.get_by_role('button').last).to_have_attribute('aria-pressed', 'true')
                    position_card_below_header(panel)
                    assert_comparison_readable(comparisons.get_by_role('button').last)
                    player = page.locator('.global-now-playing')
                    expect(player).to_be_visible()
                    assert_card_unobstructed(panel)
                    panel.screenshot(path=report_file(f'music-groups-card-{width}.png'))
                    page.screenshot(path=report_file(f'music-groups-with-player-{width}.png'))
                    liked.screenshot(path=report_file(f"likes-selected-{width}.png"))
                    measured_pairs = {tuple(sorted((a, b))) for a, b, _score in measured}
                    left, right = next((a, b) for a in likes for b in likes
                                       if a < b and (a, b) not in measured_pairs)
                    hover_canvas_pair(page, heatmap, left, right)
                    expect(liked.locator(".taste-liked-heatmap-reading")).to_have_text("No comparison recorded")
                    while liked.get_by_role('button', name='Zoom in', exact=True).is_enabled():
                        liked.get_by_role("button", name="Zoom in", exact=True).click()
                    liked.locator(".taste-liked-heatmap-layout").screenshot(path=report_file(f"heatmap-zoomed-{width}.png"))
                    liked.screenshot(path=report_file(f"likes-zoomed-{width}.png"))
                    # Begin at the first group so dragging up necessarily pans
                    # into later rows, rather than hitting a viewport boundary.
                    liked.get_by_role('button', name='Show all', exact=True).click()
                    ordered = json.loads(heatmap.get_attribute('data-group-ids'))
                    hover_canvas_pair(page, heatmap, ordered[0], ordered[0])
                    while liked.get_by_role('button', name='Zoom in', exact=True).is_enabled():
                        liked.get_by_role('button', name='Zoom in', exact=True).click()
                    first_row = heatmap.get_attribute("data-first-row")
                    box = heatmap.bounding_box()
                    page.mouse.move(box["x"] + box["width"] * .75, box["y"] + box["height"] * .75)
                    page.mouse.down()
                    page.mouse.move(box["x"] + box["width"] * .5, box["y"] + box["height"] * .5, steps=4)
                    page.mouse.up()
                    expect(heatmap).not_to_have_attribute("data-first-row", first_row)
                    liked.screenshot(path=report_file(f"likes-panned-{width}.png"))
                    liked.get_by_role("button", name="Show all", exact=True).click()
                    expect(heatmap).to_have_attribute("data-visible-groups", str(count))
                    liked.locator(".taste-liked-heatmap-layout").screenshot(path=report_file(f"heatmap-overview-{width}.png"))
                    evidence[str(width)] = {
                        "coverage": liked.locator(".taste-liked-coverage-label").all_text_contents(),
                        "viewport": {"width": width, "height": height},
                        "card_height": panel.bounding_box()['height'],
                        "player": player.bounding_box(),
                        "controls_and_legend_unobstructed": True,
                        "scrollbar": comparisons.evaluate('el => getComputedStyle(el).scrollbarColor'),
                        "heatmap_groups": count,
                        "heatmap_width": heatmap.bounding_box()["width"],
                        "heatmap_measured_pairs": len(measured),
                        "heatmap_unknown_pairs": count * (count - 1) // 2 - len(measured),
                        "palette_samples": palette_samples,
                        "heat_coverage": heat_coverage,
                    }
                    Path(report_file(f'heatmap-data-{width}.json')).write_text(json.dumps(graph))
                    for selector, name in (("#taste-genre-portrait", "genres"),
                                           ('[aria-label="Era portrait"]', "eras")):
                        section = profile.locator(selector)
                        section.scroll_into_view_if_needed()
                        assert "Dashed ring:" not in section.inner_text()
                        expect(section.locator("svg")).not_to_have_count(0)
                        section.screenshot(path=report_file(f"{name}-{width}.png"))
                    influence = page.locator("#taste-playlist-influence")
                    influence.scroll_into_view_if_needed()
                    expect(influence.locator(".playlist-influence, .playlist-influence-empty")).to_be_visible(timeout=90000)
                    influence.screenshot(path=report_file(f"influences-{width}.png"))
                    rows = influence.locator(".playlist-influence-row")
                    evidence[str(width)]["influences"] = influence.inner_text()
                    if rows.count():
                        rows.first.click()
                        expect(rows.first).to_have_attribute("aria-pressed", "true")
                        influence.screenshot(path=report_file(f"influences-selected-{width}.png"))
                        page.keyboard.press("Escape")
                        expect(rows.first).to_have_attribute("aria-pressed", "false")
                    page.screenshot(path=report_file(f"profile-full-{width}.png"), full_page=True)
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                source_root = Path(__file__).parents[2]
                evidence["source_hashes"] = {
                    name: sha256((source_root / name).read_bytes()).hexdigest()
                    for name in (
                        "src/yt_playlist/web/templates/_partials/taste_profile.html",
                        "src/yt_playlist/web/templates/_partials/taste_viz.html",
                        "src/yt_playlist/rec/taste_analysis.py",
                        "src/yt_playlist/library/taste_composition.py",
                        "src/yt_playlist/repos/listening_analytics.py",
                        "src/yt_playlist/web/static/taste-liked-heatmap.js",
                        "src/yt_playlist/web/static/app-styles.css",
                    )
                }
                Path(report_file("review-evidence.json")).write_text(json.dumps(evidence, indent=2))
                expect(liked.get_by_role("heading", name="The shape of your likes", exact=True)).to_be_visible()
                expect(liked.get_by_text(
                    "Your liked songs by genre and music group.", exact=True)).to_have_count(0)
                expect(liked.get_by_text(
                    "Music groups bring together similar songs.", exact=True)).to_have_count(0)
                expect(liked.get_by_role("heading", name="Music groups", exact=True)).to_be_visible()
                assert page_errors == []
