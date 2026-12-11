"""Exercise the rendered matrix by group identity, without invoking chart methods."""
import json


def canvas_pair_point(canvas, left, right):
    state = canvas.evaluate('(el) => ({...el.dataset})')
    ids = json.loads(state['groupIds'])
    row, col = ids.index(left), ids.index(right)
    span = float(state['visibleGroups'])
    x = col + .5 - float(state['firstCol'])
    y = row + .5 - float(state['firstRow'])
    assert 0 <= x < span and 0 <= y < span, 'Requested pair is outside the displayed viewport'
    return ((28 + x * 544 / span) / 600, (28 + y * 544 / span) / 600)


def hover_canvas_pair(page, canvas, left, right):
    canvas.scroll_into_view_if_needed()
    x, y = canvas_pair_point(canvas, left, right)
    box = canvas.bounding_box()
    page.mouse.move(box['x'] + x * box['width'], box['y'] + y * box['height'])
    canvas.evaluate('''async () => {
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }''')


def canvas_pair_color(canvas, left, right):
    return canvas.evaluate('''(el, point) => [...el.getContext('2d').getImageData(
      Math.floor(el.width * point[0]), Math.floor(el.height * point[1]), 1, 1).data]''',
      canvas_pair_point(canvas, left, right))


def position_card_below_header(card):
    card.evaluate('''async el => {
      await new Promise(requestAnimationFrame); await new Promise(requestAnimationFrame);
      const box = el.getBoundingClientRect();
      const headers = [...document.querySelectorAll('.topbar, .setup-status')]
        .map(el => el.getBoundingClientRect()).filter(header => header.left < box.right && header.right > box.left);
      window.scrollTo({top: scrollY + box.top - Math.max(0, ...headers.map(header => header.bottom)) - 16,
        behavior: 'instant'});
    }''')


def assert_card_unobstructed(card):
    bounds = card.evaluate('''el => {
      const box = el.getBoundingClientRect();
      const player = document.querySelector('.global-now-playing').getBoundingClientRect();
      const headers = [...document.querySelectorAll('.topbar, .setup-status')]
        .map(el => el.getBoundingClientRect()).filter(header => header.left < box.right && header.right > box.left);
      return {card: box.toJSON(), player: player.toJSON(),
        headerBottom: Math.max(0, ...headers.map(header => header.bottom)), viewportHeight: innerHeight};
    }''')
    box, player = bounds['card'], bounds['player']
    assert box['top'] >= bounds['headerBottom'] and box['bottom'] <= bounds['viewportHeight'], bounds
    assert box['right'] <= player['left'] or box['left'] >= player['right'] or box['bottom'] <= player['top'], bounds
    for control in card.locator('.taste-liked-heatmap-actions button, .taste-liked-heatmap-key > span').all():
        assert control.evaluate('''el => {
          const box = el.getBoundingClientRect();
          return el.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
        }'''), control.text_content()


def assert_comparison_readable(button):
    bounds = button.evaluate('''el => {
      const list = el.closest('.taste-liked-comparisons').getBoundingClientRect();
      return {list: list.toJSON(), text: el.innerText,
        parts: [...el.querySelectorAll('.taste-liked-comparison-name, strong, .taste-liked-comparison-count, .taste-liked-comparison-bar')]
          .map(part => part.getBoundingClientRect().toJSON())};
    }''')
    clip = bounds['list']
    assert all(part['top'] >= clip['top'] - 1 and part['bottom'] <= clip['bottom'] + 1
               and part['left'] >= clip['left'] and part['right'] <= clip['right']
               for part in bounds['parts']), bounds
