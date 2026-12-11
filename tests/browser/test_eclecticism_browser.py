"""Inspect one real score through its normal page and its musical evidence layers."""
import json
from pathlib import Path

from playwright.sync_api import expect

from tests.conftest import seed_catalog_track
from tests.derived_rating_support import seed_like
from tests.test_eclecticism import publish_profiles


def reading(section):
    return json.loads(section.locator('[data-eclecticism]').text_content())


def test_eclecticism_empty_unknown_populated_and_changed(store, page, request):
    live_app = request.getfixturevalue('live_app')
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.add_init_script('''
      window.eclecticismTipDismissals = [];
      const remove = DOMTokenList.prototype.remove;
      DOMTokenList.prototype.remove = function(...tokens) {
        if (this.contains('viz-tip') && tokens.includes('on')) {
          window.eclecticismTipDismissals.push({at: performance.now(), scrollY,
            stack: new Error('popover dismissal').stack});
        }
        return remove.apply(this, tokens);
      };
    ''')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/playlists')
    page.get_by_role('button', name='Tools', exact=True).click()
    entry = page.get_by_role('link', name='Taste model', exact=True)
    expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
    expect(entry).to_be_visible()
    entry.click()
    page.get_by_role('tab', name='Taste profile', exact=True).click()
    section = page.locator('.taste-eclecticism')
    expect(section.get_by_text('Your musical range', exact=True)).to_have_count(0)
    expect(section.get_by_text('Still taking shape', exact=True)).to_be_visible()
    expect(section.locator('.taste-eclecticism-score')).to_have_count(0)
    assert reading(section)['score'] is None
    expect(section.locator('.taste-eclecticism-axis')).to_have_count(6)
    assert all(value['value'] is None for value in reading(section)['layers']['combined']['axes'])
    output = Path(request.config.getoption('output'))
    section.screenshot(path=output / 'eclecticism-empty-1440.png')

    for title in ('soft', 'forceful'):
        key = f'{title}|artist'
        seed_catalog_track(store, key, title.title(), 'Artist', video_id=title, genre='Techno')
        seed_like(store, key, 1)
    page.reload()
    expect(section.get_by_text('Still taking shape', exact=True)).to_be_visible()
    expect(section).to_contain_text('More musical details are needed')
    section.screenshot(path=output / 'eclecticism-genre-only-1440.png')
    # Different recordings in one genre can have very different sound.
    publish_profiles(store, {'soft|artist': {'intensity': 0, 'instrumental': 1, 'mood_acoustic': 1},
                             'forceful|artist': {'intensity': 1, 'instrumental': 0, 'mood_acoustic': 0}})
    page.reload()
    expect(section.locator('.taste-eclecticism-score strong')).to_have_text('75')
    page.screenshot(path=output / 'eclecticism-profile-populated-1440.png', full_page=True)
    data = reading(section)
    assert data['score'] == 75
    assert data['layers']['combined']['axes'][0]['value'] == 0
    assert data['layers']['combined']['axes'][1]['value'] is None
    assert data['estimated']
    expect(section).not_to_contain_text('Each spoke shows variety within that dimension.')
    expect(section).not_to_contain_text('Higher scores mean your interests')
    expect(section).not_to_contain_text('Current likes and continued listening in the past year carry equal weight.')
    expect(section.locator('svg title, [title]')).to_have_count(0)
    page.evaluate('''() => {
      window.eclecticismPopoverEvents = [];
      for (const kind of ['scroll', 'mouseover', 'mouseout', 'focusin', 'focusout',
                          'htmx:beforeSwap', 'htmx:afterSwap']) {
        document.addEventListener(kind, event => {
          const target = event.target;
          if (kind !== 'scroll' && !kind.startsWith('htmx:') &&
              !target.closest?.('.taste-eclecticism, .viz-tip')) return;
          window.eclecticismPopoverEvents.push({kind, at: performance.now(), scrollY,
            target: target.nodeName + '.' + (target.getAttribute?.('class') || ''),
            related: event.relatedTarget?.nodeName,
            tip: document.querySelector('.viz-tip')?.className});
        }, true);
      }
    }''')
    def _save_popover_events():
        output.mkdir(parents=True, exist_ok=True)
        (output / 'eclecticism-popover-events.json').write_text(
            json.dumps(page.evaluate('''({events: window.eclecticismPopoverEvents,
                                         dismissals: window.eclecticismTipDismissals})'''), indent=2))

    request.addfinalizer(_save_popover_events)
    section.evaluate("el => el.scrollIntoView({block: 'end', behavior: 'instant'})")
    energy = section.locator('.taste-eclecticism-axis').nth(2)
    # Use the visible label's coordinates. Locator.hover's automatic SVG
    # scrolling can move the page after the pointer has already arrived.
    box = energy.bounding_box()
    assert 0 <= box['y'] < box['y'] + box['height'] <= 1000
    page.mouse.move(box['x'] + box['width']/2, box['y'] + box['height']/2)
    tip = page.locator('.viz-tip.on')
    expect(tip).to_contain_text('Energy & density')
    expect(tip).to_contain_text('100 / 100')
    expect(tip).to_contain_text('2 / 2')
    page.screenshot(path=output / 'eclecticism-pointer-popover.png')
    # The shared popover also works without a pointer, on unknown dimensions.
    rhythm = section.locator('.taste-eclecticism-axis').nth(1)
    rhythm.focus()
    expect(tip).to_contain_text('Rhythm & tempo')
    expect(tip).to_contain_text('Unknown')
    expect(tip).to_contain_text('0 / 2')
    page.screenshot(path=output / 'eclecticism-keyboard-popover.png')
    rhythm.press('Tab')
    expect(energy).to_be_focused()
    expect(tip).to_contain_text('Energy & density')
    # Missing rhythm/mood makes gaps instead of a filled zero-valued polygon.
    assert section.locator('.taste-eclecticism-shape').evaluate("el => getComputedStyle(el).fill") == 'none'
    combined_path = section.locator('.taste-eclecticism-shape').get_attribute('d')
    headline = section.locator('.taste-eclecticism-score').inner_text()
    section.get_by_role('button', name='Listening', exact=True).click()
    expect(section.get_by_role('button', name='Listening', exact=True)).to_have_attribute('aria-pressed', 'true')
    expect(section.locator('.taste-eclecticism-layer-note')).to_have_text('No continued listening recorded in the past year.')
    expect(section.locator('.taste-eclecticism-shape')).to_have_attribute('d', '')
    assert section.locator('.taste-eclecticism-score').inner_text() == headline
    section.screenshot(path=output / 'eclecticism-listening-empty-1440.png')
    section.get_by_role('button', name='Likes', exact=True).click()
    expect(section.locator('.taste-eclecticism-shape')).to_have_attribute('d', combined_path)
    assert section.locator('.taste-eclecticism-score').inner_text() == headline
    for width, height in ((1440, 900), (1024, 768), (1280, 720), (1920, 1080)):
        page.set_viewport_size({'width': width, 'height': height})
        section.get_by_role('button', name='Combined', exact=True).focus()
        section.evaluate("el => el.scrollIntoView({block: 'end', behavior: 'instant'})")
        assert section.evaluate('el => el.scrollWidth <= el.clientWidth')
        assert section.bounding_box()['y'] + section.bounding_box()['height'] <= height + 1
        section.screenshot(path=output / f'eclecticism-partial-{width}.png')
    assert errors == []
