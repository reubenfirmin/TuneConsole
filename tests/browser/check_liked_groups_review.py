"""Independent rendered acceptance using detached read-only native graph data."""
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.liked_heatmap_support import hover_canvas_pair


pytestmark = pytest.mark.browser


def test_current_library_music_groups_fit_above_the_ordinary_player(
        store, page, request, monkeypatch):
    from yt_playlist.library import taste_composition

    observation = json.loads(Path(
        '/tmp/tuneconsole-root-review-1845-native-landscape-20261204.json').read_text())
    landscape = observation['landscape']
    graph = landscape['graph']
    monkeypatch.setattr(taste_composition, 'liked_landscape', lambda *_: landscape)
    page.route('**/bridge/status', lambda route: route.fulfill(json={
        'connected': True, 'now_playing': {
            'video_id': 'review-paused-song', 'title': 'Paused review song', 'artist': 'Review artist',
            'paused': True, 'source': {'kind': 'playlist', 'title': 'Saved playlist',
                                     'url': '/playlists/1'},
        },
    }))
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(live_app + '/playlists')
    page.get_by_role('button', name='Tools', exact=True).click()
    expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
    entry = page.get_by_role('link', name='Taste model', exact=True)
    expect(entry).to_be_visible()
    page.screenshot(path=output / 'music-groups-tools-entry.png')
    entry.click()
    page.get_by_role('tab', name='Taste profile', exact=True).click()
    card = page.locator('.taste-liked-group')
    canvas = card.locator('canvas')
    expect(canvas).to_have_attribute('data-layout-ready', 'true')
    expect(page.locator('.global-now-playing')).to_be_visible()
    expect(card.locator('.taste-liked-coverage-label')).to_have_text(
        f"{landscape['group_mapped']} of {landscape['total']} likes · {landscape['group_count']} groups")
    assert json.loads(card.locator('[data-taste-liked-heatmap]').text_content()) == graph
    assert card.locator('.taste-liked-heatmap-detail .taste-liked-heatmap-actions').count() == 1
    page.screenshot(path=output / 'music-groups-complete-profile-1440.png', full_page=True)

    def align():
        card.evaluate('''async el => {
          await new Promise(requestAnimationFrame); await new Promise(requestAnimationFrame);
          const box = el.getBoundingClientRect();
          const headers = [...document.querySelectorAll('.topbar, .setup-status')]
            .map(el => el.getBoundingClientRect()).filter(r => r.left < box.right && r.right > box.left);
          window.scrollTo({top: scrollY + box.top - Math.max(0, ...headers.map(r => r.bottom)) - 16,
            behavior: 'instant'});
          await new Promise(requestAnimationFrame); await new Promise(requestAnimationFrame);
        }''')

    def unobstructed():
        bounds = card.evaluate('''el => {
          const card = el.getBoundingClientRect();
          const player = document.querySelector('.global-now-playing').getBoundingClientRect();
          const headerBottom = Math.max(0, ...[...document.querySelectorAll('.topbar, .setup-status')]
            .map(el => el.getBoundingClientRect()).filter(r => r.left < card.right && r.right > card.left)
            .map(r => r.bottom));
          return {card:card.toJSON(), player:player.toJSON(), headerBottom, height:innerHeight,
            overflow:el.scrollHeight > el.clientHeight + 1,
            controls:[...el.querySelectorAll('.taste-liked-heatmap-actions button, .taste-liked-heatmap-key > span')]
              .map(control => { const r = control.getBoundingClientRect(); return {
                label:control.textContent.trim(), reachable:control.contains(
                  document.elementFromPoint(r.x+r.width/2, r.y+r.height/2))}; })};
        }''')
        box, player = bounds['card'], bounds['player']
        assert box['top'] >= bounds['headerBottom'] and box['bottom'] <= bounds['height'], bounds
        assert box['right'] <= player['left'] or box['left'] >= player['right'] or box['bottom'] <= player['top'], bounds
        assert not bounds['overflow'] and all(c['reachable'] for c in bounds['controls']), bounds
        return bounds

    ids = {node['id'] for node in graph['nodes']}
    measured = [edge for edge in graph['edges'] if edge[0] != edge[1] and set(edge[:2]) <= ids]
    strong = max(measured, key=lambda edge: edge[2] * edge[3])
    weak = min((edge for edge in measured if edge[2] > .9), key=lambda edge: edge[3])
    known = {frozenset(edge[:2]) for edge in measured}
    missing = next((a, b) for a in ids for b in ids if a != b and frozenset((a, b)) not in known)
    report = {'dataset': 'Detached native read-only landscape in isolated fixture app',
        'observation_utc': observation['observed_utc'], 'source_files': observation['source_files'],
        'browser': page.context.browser.version, 'views': []}
    for width, height in ((1024, 768), (1440, 900), (1920, 1080)):
        page.set_viewport_size({'width': width, 'height': height})
        card.get_by_role('button', name='Show all', exact=True).click(force=True)
        expect(canvas).to_have_attribute('data-visible-groups', str(len(ids)))
        view = {'width': width, 'cases': []}
        report['views'].append(view)
        for name, pair in (('supported', strong), ('thin-evidence', weak), ('missing', missing)):
            hover_canvas_pair(page, canvas, pair[0], pair[1])
            expected = 'No comparison recorded'
            if name != 'missing':
                amount = Decimal(str(pair[2] * 100)).quantize(Decimal('.1'), rounding=ROUND_HALF_UP)
                expected = f"Resemblance: {format(amount, 'f').removesuffix('0').removesuffix('.')}%"
            expect(card.locator('.taste-liked-heatmap-reading')).to_have_text(expected)
            align()
            view['cases'].append({'name': name, 'pair': pair, 'reading': expected,
                                  'bounds': unobstructed()})
            page.screenshot(path=output / f'music-groups-{name}-{width}.png')
            if name == 'supported':
                reading = card.locator('.taste-liked-comparisons').evaluate('''el => {
                  const list = el.getBoundingClientRect();
                  const rows = [...el.querySelectorAll('button')].map(button => {
                    const name = button.querySelector('.taste-liked-comparison-name').getBoundingClientRect();
                    const score = button.querySelector('strong').getBoundingClientRect();
                    return {text:button.innerText, name:name.toJSON(), score:score.toJSON(),
                      readable:name.top >= list.top && name.bottom <= list.bottom &&
                        score.top >= list.top && score.bottom <= list.bottom};
                  });
                  return {list:list.toJSON(), rows};
                }''')
                (output / f'music-groups-related-readable-{width}.json').write_text(
                    json.dumps(reading, indent=2) + '\n')
                assert any(row['readable'] for row in reading['rows']), reading
        hover_canvas_pair(page, canvas, strong[0], strong[1])
        related = card.locator('.taste-liked-comparisons')
        expect(related).to_have_css('scrollbar-width', 'thin')
        assert related.evaluate('el => el.scrollHeight > el.clientHeight')
        last = related.get_by_role('button').last
        last.scroll_into_view_if_needed()
        last.click()
        expect(last).to_have_attribute('aria-pressed', 'true')
        view['last_related'] = last.inner_text()
        align()
        unobstructed()
        page.screenshot(path=output / f'music-groups-last-related-{width}.png')
        canvas.focus()
        before = card.locator('.taste-liked-heatmap-detail').inner_text()
        canvas.press('ArrowRight')
        assert card.locator('.taste-liked-heatmap-detail').inner_text() != before
        order = json.loads(canvas.get_attribute('data-group-ids'))
        hover_canvas_pair(page, canvas, order[0], order[0])
        while card.get_by_role('button', name='Zoom in', exact=True).is_enabled():
            card.get_by_role('button', name='Zoom in', exact=True).click()
        first = canvas.get_attribute('data-first-row')
        box = canvas.bounding_box()
        page.mouse.move(box['x'] + box['width'] * .75, box['y'] + box['height'] * .75)
        page.mouse.down()
        page.mouse.move(box['x'] + box['width'] * .5, box['y'] + box['height'] * .5, steps=5)
        page.mouse.up()
        expect(canvas).not_to_have_attribute('data-first-row', first)
        card.get_by_role('button', name='Show all', exact=True).click()
        expect(canvas).to_have_attribute('data-visible-groups', str(len(ids)))
    css_url = page.locator('link[href*="/app-styles.css?"]').get_attribute('href')
    report['served_css_sha256'] = sha256(page.request.get(live_app + css_url).body()).hexdigest()
    current_css = Path(__file__).resolve().parents[2] / 'src/yt_playlist/web/static/app-styles.css'
    assert report['served_css_sha256'] == sha256(current_css.read_bytes()).hexdigest()
    assert not errors
    (output / 'music-groups-rendered-review.json').write_text(json.dumps(report, indent=2) + '\n')
